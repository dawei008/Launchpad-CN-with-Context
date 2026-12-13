"""Launchpad memory-extractor. One Lambda, one message kind:

  memory_extract — read one turn event (+ up to N previous events of the session) from
                   S3, retrieve the actor's nearest EXISTING facts / preferences as
                   candidates, ask the extraction model for per-item operations (add /
                   update / supersede / delete / noop — merge strategy v2) plus a
                   session summary, embed
                   with the hub's active embedding row, dedupe (cosine >= 0.92), apply the
                   ops to this environment's memory index (`launchpad-memory` /
                   `launchpad-<env>-memory`), then run the bounded consolidation pass
                   (per-actor caps, soft TTL) and the rolling actor summary; record the job
                   in its jobs index (idempotent per event key).

A message of any other kind (an older release's knowledge-base ingestion still in the queue
at an upgrade, for one) is dropped as poison, never retried.

Models: every message names its embedding model and, for an extraction, its chat model as
descriptors of the hub's registry rows (an OpenAI-compatible provider — the model gateway);
nothing is built in, so a message without them is failed with `model_resolution`.
Credentials: a provider's key is resolved from its AgentCore Identity API-key provider's
backing secret (docs/cn/interfaces/model-credential.md). Never logged, never written to a
job doc.

This module is bundled alone (`Code.from_asset`, no package install step) and must
only import stdlib + boto3/botocore + its sibling `opensearch_http.py` — never
`app.*`.
"""

import hashlib
import json
import logging
import math
import os
import re
import time
import traceback
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from urllib.error import HTTPError

import boto3
import urllib3
from botocore.exceptions import BotoCoreError, ClientError
from opensearch_http import (
    ACTOR_SUMMARY_MAX_WORDS,
    ACTOR_SUMMARY_SOURCES,
    CONSOLIDATE_MAX_RECORDS,
    DEDUPE_COSINE,
    EMBED_MAX_CHARS,
    EXTRACTED_STRATEGIES,
    INDEX_ENV_VAR,
    MERGE_GRAY_ZONE_LOW,
    OpenSearchError,
    OpenSearchHttp,
    active_record_filter,
    actor_summary_namespace,
    cosine,
    jobs_index,
    memory_index,
    normalize_merge_settings,
    parse_event_key,
    summary_record_id,
    ttl_cutoff_filter,
)

# This Lambda belongs to one environment (the memory stack sets LAUNCHPAD_ENV_NAME); its
# two fixed indices are that environment's. Without the variable there are no index
# names — the import fails rather than fall back to unprefixed ones.
ENV_NAME = os.environ.get(INDEX_ENV_VAR, "")
MEMORY_INDEX = memory_index(ENV_NAME)
JOBS_INDEX = jobs_index(ENV_NAME)

# every message the hub or a runtime sends carries `embedding: {model_id, kind,
# base_url, api_model_name, credential_provider, dimension, max_chars}` — the registry's
# ACTIVE embedding row at send time (`services/embedding_backend.message_block`) — and a
# `memory_extract` message also `extract_model`, the `memory_extract` role's row.
# `embedder_for` / `chat_model_for` build the clients from them through
# GetApiKeyCredentialProvider + GetSecretValue on the row's provider (`memory_stack.py`
# grants this environment's model credential family).
KIND_OPENAI_COMPATIBLE = "openai_compatible"
EMBED_TIMEOUT_S = 30
CONTEXT_EVENTS = int(os.environ.get("LAUNCHPAD_EXTRACT_CONTEXT_EVENTS", "4"))
# The transcript (`CONTEXT_EVENTS` + the new
# turn) is embedded whole for candidate retrieval and sent to the extraction model; both calls
# cap the input at 8192 tokens (`ValidationException … Too many input tokens. Max input tokens:
# 8192, request input token count: 9067` from the embedding model). CJK text runs
# at ≈1.1–1.5 tokens per character, so the embedder's own 8000-character cut is not enough.
# The transcript is fitted to this many characters BEFORE any model call — oldest context
# events dropped first, then the turn's text truncated — and a size refusal that still gets
# through is retried ONCE with the context dropped and the turn halved, then PERMANENT.
MAX_PROMPT_CHARS = int(os.environ.get("LAUNCHPAD_EXTRACT_MAX_PROMPT_CHARS", "6000"))
MIN_PROMPT_CHARS = 400  # the shrink never cuts the turn below this
_TRUNCATION_MARKER = "\n[… truncated]"
# What the model APIs say when the prompt is too large — a PERMANENT 400, never a redelivery
# (as a RetryableError it would take 4 receives to the DLQ and the extraction would be lost).
_INPUT_TOO_LONG_RE = re.compile(
    r"too many input tokens|input (?:is )?too long|input token count|prompt is too long|"
    r"(?:maximum |max )?(?:context|input) length|context_length_exceeded|"
    r"exceeds the (?:maximum |max )?(?:number of )?(?:input |context )?tokens|too long for",
    re.IGNORECASE,
)

# What the model APIs say when the
# `temperature` field is sent to a model that does not take it ("This model doesn't support
# the temperature field. Remove temperature and try again."; "Unsupported
# parameter: 'temperature'"). A 400 of
# this shape is retried ONCE without the field before any classification.
_TEMPERATURE_REJECTED_RE = re.compile(r"temperature", re.IGNORECASE)

MAX_TOKENS = 2048  # a reasoning model needs >= 256 or the text block is empty.
# Reasoning can consume the entire small budget without a text block. Retry only
# an explicit output-token stop, once, while the operation is still a read-only model call.
RETRY_MAX_TOKENS = 8192
MODEL_CONNECT_TIMEOUT_S = 5
MODEL_READ_TIMEOUT_S = 120
MODEL_READ_TIMEOUT_ENV = "LAUNCHPAD_EXTRACT_MODEL_READ_TIMEOUT_SECONDS"
MODEL_FINISH_RESERVE_S = 90
_remaining_seconds: ContextVar[Callable[[], float] | None] = ContextVar(
    "memory_extractor_remaining_seconds", default=None
)
MAX_ITEMS_PER_STRATEGY = 20
# Merge strategy v2: how many existing records the model sees as candidates, the
# confidence a model item gets when it names none, and the floor under which an explicit
# `delete` is not honoured (a retraction must be stated, not guessed).
CANDIDATE_K = 8
DEFAULT_CONFIDENCE = 0.8
DELETE_MIN_CONFIDENCE = 0.6
EXPIRE_MAX_PER_EVENT = 50

# every extraction / summary prompt records only what was said — handed a user
# question with no assistant answer, a model answers it itself (and an invented rule is
# stored as a long-term "fact")
_ONLY_WHAT_WAS_SAID = (
    "Record only what the conversation itself says. Never answer the user's questions "
    "yourself and never add facts, figures or outside knowledge that nobody in the "
    "conversation stated."
)
_OP_RULES = (
    'Reply with a JSON array of operations. Each operation is an object with "op" '
    '("add" | "update" | "supersede" | "delete" | "noop"), "target_id" (the id of an '
    'EXISTING item, or null), "confidence" (0 to 1), and the item fields described above. '
    "Rules: `add` = a new item no existing one covers (target_id null); `update` = an "
    "existing item is refined or corrected in place (target_id required, give the corrected "
    "item); `supersede` = a new item replaces an existing one that is no longer true "
    "(target_id = the old item, give the new item); `delete` = ONLY when the user explicitly "
    "retracts an existing item (target_id required, no item fields); `noop` = the "
    "conversation changes nothing. Never invent anything the user did not say. "
    + _ONLY_WHAT_WAS_SAID + " Reply with [] "
    "when there is nothing to record. No prose, no markdown code fences — JSON only."
)
FACTS_PROMPT = (
    "You maintain a user's long-term memory. The user message lists the EXISTING facts "
    "about the user (each with an id) and then the conversation. Extract atomic, durable "
    'facts about the user: an item has one field, "text" (one fact). ' + _OP_RULES
)
PREFERENCES_PROMPT = (
    "You maintain a user's long-term memory. The user message lists the EXISTING "
    "preferences of the user (each with an id) and then the conversation. Extract the "
    'user\'s stated preferences: an item has the fields "preference" (str) and "category" '
    "(str). " + _OP_RULES
)
SUMMARY_PROMPT = (
    "Summarize this conversation so far in 120 words or fewer: what the user asked and what "
    "the assistant replied. " + _ONLY_WHAT_WAS_SAID + " Plain text, no markdown, no preamble."
)
CONSOLIDATE_PROMPT = (
    "You maintain a user's long-term memory, which has grown past its size limit. The user "
    "message lists memory records (each with an id). Merge records that describe the same "
    "or closely related things into fewer, equally precise records; keep every distinct "
    "detail, drop nothing that is not implied by another record. Reply with a JSON array of "
    'objects shaped {"text": str, "merges": [id, ...], "confidence": 0 to 1}, where '
    '"merges" lists two or more input ids the new record replaces. Records that cannot be '
    "merged with any other are simply not mentioned. Reply with [] when nothing can be "
    "merged. No prose, no markdown code fences — JSON only."
)
ACTOR_SUMMARY_PROMPT = (
    "The user message lists summaries of a user's recent conversations with an assistant, "
    f"newest first. Write ONE rolling summary of what matters across them in "
    f"{ACTOR_SUMMARY_MAX_WORDS} words or fewer: stable facts, goals, preferences, open "
    "threads. Record only what the summaries themselves say. Never answer the user's "
    "questions yourself and never add facts, figures or outside knowledge that no summary "
    "stated. Plain text, no markdown, no preamble."
)


class RetryableError(RuntimeError):
    """Transient failure — let SQS redeliver the message (reported via
    `batchItemFailures`). Never raised for a message this Lambda understood but
    whose content was unusable (bad JSON, unknown kind) — those are poison and
    must be dropped, not retried forever."""


class TurnStopped(RetryableError):
    """The event was written while the console was ending a turn its sender had
    stopped (`_stop_in_flight`). Nothing is extracted now and the message is NOT dropped:
    it is redelivered, by which time the console has removed what the agent's side wrote
    after the stop — the event of the stopped turn is then gone (acknowledged and dropped
    like any event whose file is gone), an event that was kept is extracted as usual."""


class DroppedMessage(RuntimeError):
    """The resource the message refers to no longer exists — the agent whose memory
    snapshots carried the event (deleted with the agent) — or the message names what is
    not its sender's (`check_sender`). Nothing a redelivery could fix: the message is
    acknowledged and dropped, and one WARNING line says so (never a silent cycle to the
    DLQ); where a job record exists it is marked FAILED with the reason."""


class InputTooLongError(RuntimeError):
    """PERMANENT: the embedding or extraction model refused the prompt for its
    size even after the one shrink retry. The job is FAILED with `failure_code:
    input_too_long`, the message is acknowledged and dropped — a redelivery would send the
    same prompt again."""


class ModelValidationFailure(RetryableError):
    """The model refused the request with a 400
    the request itself caused (`failure_code: model_validation`) — after the one temperature
    retry. The job is FAILED with the reason so the hub shows it, and the message is
    REDELIVERED (`batchItemFailures`) so it reaches the DLQ after `maxReceiveCount`; every
    receive logs one `outcome=failed_permanent reason=model_validation model=<id>` WARNING line.
    Acknowledged and dropped like a size refusal, the extraction would vanish
    with nothing outside the jobs index saying so. `model` is the
    extraction model the message resolved to (`chat_model_for`)."""

    def __init__(self, reason: str, *, model: str | None) -> None:
        super().__init__(reason)
        self.model = model


class ModelOutputTruncatedError(RuntimeError):
    """Both bounded model attempts exhausted their output budget; no partial ops are used."""


class ExtractionDeadlineError(RuntimeError):
    """Not enough Lambda time remains for another bounded model call and job bookkeeping."""


def _model_read_timeout() -> float:
    """One model socket read shares the fixed invocation budget with other model reads.

    120 s is an allocation ceiling, not a provider latency guarantee. A smaller remaining
    window clips the actual transport, rather than refusing all work below the ceiling.
    """
    configured = float(os.environ.get(MODEL_READ_TIMEOUT_ENV, str(MODEL_READ_TIMEOUT_S)))
    if not math.isfinite(configured) or not 1 <= configured <= MODEL_READ_TIMEOUT_S:
        raise ValueError(f"{MODEL_READ_TIMEOUT_ENV} must be between 1 and {MODEL_READ_TIMEOUT_S}")
    remaining = _remaining_seconds.get()
    available = (
        configured if remaining is None
        else remaining() - MODEL_CONNECT_TIMEOUT_S - MODEL_FINISH_RESERVE_S
    )
    if available < 1:
        raise ExtractionDeadlineError("insufficient time for model call and terminal bookkeeping")
    return min(configured, available)


def _bounded_model_text(
    call: Callable[[int, float], tuple[str, str, dict[str, Any]]], model: str,
) -> str:
    """Only the provider's explicit truncation signal authorizes the larger read-only call.

    Never return text from a truncated response, even if its prefix happens to parse as JSON.
    No prompt, response content, reasoning, credential or arbitrary provider fields are logged.
    """
    for attempt, tokens in enumerate((MAX_TOKENS, RETRY_MAX_TOKENS), start=1):
        read_timeout = _model_read_timeout()
        _diagnostic_logger.info(
            "model_request model=%s attempt=%d max_tokens=%d read_timeout_seconds=%s",
            model, attempt, tokens, read_timeout,
        )
        text, stop, usage = call(tokens, read_timeout)
        safe_stop = stop if stop in {
            "max_tokens", "length", "end_turn", "stop", "stop_sequence", "tool_use",
            "content_filtered", "guardrail_intervened", "model_context_window_exceeded",
        } else "unknown"
        output_tokens = usage.get("outputTokens") if isinstance(usage, dict) else None
        _diagnostic_logger.info(
            "model_response model=%s attempt=%d max_tokens=%d stop_reason=%s "
            "text_chars=%d output_tokens=%s read_timeout_seconds=%s",
            model, attempt, tokens, safe_stop, len(text),
            output_tokens if isinstance(output_tokens, int) else None, read_timeout,
        )
        if stop not in ("max_tokens", "length"):
            return text
    raise ModelOutputTruncatedError(
        f"model output truncated after 2 attempts (max_tokens={RETRY_MAX_TOKENS})"
    )


def _error_text(exc: BaseException) -> str:
    """The text a model-side refusal is classified on: the exception's type and message, a
    `ClientError`'s code and message and — for a 400 urllib `HTTPError` — up to 2000 bytes of
    the response body. The body is read once and PUT BACK (`exc.fp` becomes a `BytesIO` over the
    bytes read), so `is_temperature_rejection` and `is_input_too_long` can both look at the same
    exception; the body is a convenience, never a gate."""
    parts = [type(exc).__name__, str(exc)]
    if isinstance(exc, ClientError):
        error = exc.response.get("Error") or {}
        parts += [str(error.get("Code") or ""), str(error.get("Message") or "")]
    body = getattr(exc, "fp", None)  # urllib HTTPError: the response body carries the reason
    if body is not None and getattr(exc, "code", None) == 400:
        try:
            data = body.read(2000)
            exc.fp = BytesIO(data)  # type: ignore[attr-defined]
            parts.append(data.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 — the body is a convenience, never a gate
            pass
    return " ".join(parts)


def is_input_too_long(exc: BaseException) -> bool:
    """A model-side size refusal: a 400 `ValidationException` (or any error) whose text says
    the input / prompt / context is too long or has too many tokens — e.g. an
    OpenAI-compatible `context_length_exceeded`."""
    return bool(_INPUT_TOO_LONG_RE.search(_error_text(exc)))


def is_temperature_rejection(exc: BaseException) -> bool:
    """A 400 whose text names the `temperature` field ("This model
    doesn't support the temperature field", "Unsupported parameter: 'temperature'"). The chat
    retries
    ONCE without the field (`_with_temperature_fallback`); anything else is left to the size /
    validation classifiers."""
    if isinstance(exc, HTTPError):
        if exc.code != 400:
            return False
    elif isinstance(exc, ClientError):
        error = exc.response.get("Error") or {}
        status = (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if str(error.get("Code") or "") != "ValidationException" and status != 400:
            return False
    else:
        return False
    return bool(_TEMPERATURE_REJECTED_RE.search(_error_text(exc)))


def is_model_validation_error(exc: BaseException) -> bool:
    """A 400 `ValidationException`, or an OpenAI-compatible
    provider's 4xx other than 408 / 429 (the same permanent class) — the
    content / request caused it, so no redelivery can fix it (`failure_code:
    model_validation`). FAILED for the hub and REDELIVERED to the DLQ
    (`ModelValidationFailure`), never acknowledged and dropped."""
    if isinstance(exc, HTTPError):
        return 400 <= exc.code < 500 and exc.code not in (408, 429)
    return isinstance(exc, ClientError) and str(
        (exc.response.get("Error") or {}).get("Code") or "") == "ValidationException"


def _error_reason(exc: BaseException, limit: int = 300) -> str:
    text = " ".join(str(exc).split())
    reason = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return reason if len(reason) <= limit else reason[:limit] + "…"


# One line per SQS message: `message=<id> kind=<kind> job=<id> outcome=<…> duration_ms=<n>`.
# Lambda's runtime attaches its handler to the root logger at WARNING; this logger is
# raised to INFO so the ok lines reach CloudWatch too.
logger = logging.getLogger("launchpad.memory_extractor")
logger.setLevel(logging.INFO)
_diagnostic_logger = logging.getLogger("launchpad.memory_extractor.diagnostics")

_MISSING_S3_CODES = {"NoSuchKey", "NoSuchBucket", "404", "NotFound"}


def _is_missing_s3(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code", "")) in _MISSING_S3_CODES


def _extract_job_id(event_key: str) -> str:
    return "ex" + hashlib.sha1(event_key.encode()).hexdigest()[:16]


def message_job_id(body: dict[str, Any]) -> str:
    """The job id a message maps to (for the per-message log line), '' when unknown."""
    if body.get("kind") == "memory_extract" and body.get("event_key"):
        return _extract_job_id(str(body["event_key"]))
    return ""


# ----------------------------------------------------------------------------
# Bearer resolution — cached per container, never logged.
# ----------------------------------------------------------------------------

_BEARER: dict[str, str] = {}


def _secret_to_bearer(secret_string: str) -> str:
    """A Secrets Manager value for an AgentCore Identity API-key provider is
    usually `{"api_key": "..."}` (or an equivalent key) but may be a bare string
    for a hand-created secret — accept both."""
    try:
        data = json.loads(secret_string)
    except ValueError:
        return secret_string.strip()
    if isinstance(data, dict):
        for key in ("api_key", "apiKey", "key", "token"):
            value = data.get(key)
            if isinstance(value, str):
                return value
        for value in data.values():
            if isinstance(value, str):
                return value
    return secret_string.strip()


def secret_arn_of(provider: dict[str, Any]) -> str:
    """`apiKeySecretArn` from GetApiKeyCredentialProvider as a plain string.

    The cn-northwest-1 preview API returns it as ``{"secretArn": "arn:…"}`` (passed on as
    it is, GetSecretValue fails with ``ParamValidationError: Invalid type for parameter
    SecretId … type: dict``), while the Global API documents a string. Accept both.
    """
    value = provider.get("apiKeySecretArn")
    if isinstance(value, dict):
        value = value.get("secretArn") or value.get("arn")
    if not isinstance(value, str) or not value:
        raise RuntimeError("GetApiKeyCredentialProvider returned no usable apiKeySecretArn")
    return value


def refresh_bearer(control: Any, secrets: Any, provider_name: str) -> str:
    """Drop the cached bearer of ``provider_name`` and resolve it again — the
    self-heal after a 401 / 403 from an OpenAI-compatible provider (a key rotated in Identity
    after this container cached the old one)."""
    _BEARER.pop(provider_name, None)
    return resolve_bearer(control, secrets, provider_name)


def _is_auth_refusal(exc: BaseException) -> bool:
    return isinstance(exc, HTTPError) and exc.code in (401, 403)


def resolve_bearer(control: Any, secrets: Any, provider_name: str) -> str:
    """`GetApiKeyCredentialProvider` -> secret ARN -> `GetSecretValue` -> bearer,
    cached in-process by provider name so a warm container never re-fetches."""
    if provider_name in _BEARER:
        return _BEARER[provider_name]
    provider = control.get_api_key_credential_provider(name=provider_name)
    arn = secret_arn_of(provider)
    secret_string = secrets.get_secret_value(SecretId=arn)["SecretString"]
    _BEARER[provider_name] = _secret_to_bearer(secret_string)
    return _BEARER[provider_name]


# ----------------------------------------------------------------------------
# Dependencies
# ----------------------------------------------------------------------------


@dataclass
class Deps:
    s3: Any
    opensearch: Any
    now: Callable[[], datetime]
    env: dict[str, Any]
    # test seam: the embedder a message WITHOUT an `embedding` descriptor uses. None in
    # production — such a message names no model and is failed (`model_resolution`)
    embedder: Any = None
    # the Identity control + Secrets Manager clients `embedder_for` / `chat_model_for`
    # resolve a row's key with (None in tests → a message with a descriptor is a loud error)
    control: Any = None
    secrets: Any = None
    # test seam: ``post(url, headers, body_bytes) -> bytes``; None = urllib
    http_post: Any = None
    # the extraction chat model of the message being processed (`chat_model_for`
    # sets it from the message's `extract_model` block). A value handed in is the test seam
    # for a message without the block; None in production — such a message is failed
    chat: Any = None


class OpenAIEmbedder:
    """``POST {base_url}/embeddings`` on an OpenAI-compatible endpoint — the Lambda twin of
    `app/services/embedding_backend.OpenAIEmbedder` (stdlib only: no httpx in the bundle).
    ``embed(text) -> list[float]``; a vector of
    another length than the descriptor's `dimension` is refused (the index mapping cannot
    hold it). The key is a header argument only — never logged, never in the environment."""

    def __init__(self, *, base_url: str, api_key: str, api_model_name: str,
                 dimension: int | None, max_chars: int | None, post: Any = None,
                 refresh_key: Callable[[], str] | None = None) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.model_id = api_model_name
        self.api_model_name = api_model_name
        self.dimensions = int(dimension) if dimension else None
        self.max_chars = int(max_chars) if max_chars else EMBED_MAX_CHARS
        self._headers = {"Authorization": f"Bearer {api_key}",
                         "Content-Type": "application/json"}
        self._post = post or _urllib_post
        self._refresh_key = refresh_key  # re-resolve the credential on 401 / 403

    def _post_with_reauth(self, url: str, body: bytes) -> bytes:
        """One POST; a 401 / 403 re-resolves the credential ONCE (`refresh_key`, the cached
        client object keeps the new header) and retries once — a key rotated in Identity
        heals itself; a second refusal propagates (→ `model_validation`: FAILED for the hub
        and redelivered to the DLQ)."""
        try:
            return self._post(url, self._headers, body)
        except HTTPError as exc:
            if not _is_auth_refusal(exc) or self._refresh_key is None:
                raise
            logger.warning("%s: %s %s from the provider — re-resolving the credential once",
                           type(self).__name__, exc.code, exc.reason)
            self._headers["Authorization"] = f"Bearer {self._refresh_key()}"
            return self._post(url, self._headers, body)

    def embed(self, text: str) -> list[float]:
        body = json.dumps({"model": self.api_model_name,
                           "input": text[: self.max_chars]}).encode("utf-8")
        raw = self._post_with_reauth(f"{self.base_url}/embeddings", body)
        data = json.loads(raw)
        vector = [float(x) for x in data["data"][0]["embedding"]]
        if self.dimensions and len(vector) != self.dimensions:
            raise RuntimeError(
                f"{self.api_model_name} returned a {len(vector)}-dimensional vector; the "
                f"message's embedding descriptor declares {self.dimensions}"
            )
        return vector


def _urllib_post(url: str, headers: dict[str, str], body: bytes) -> bytes:
    from urllib import request as _request

    req = _request.Request(url, data=body, headers=headers, method="POST")
    with _request.urlopen(req, timeout=EMBED_TIMEOUT_S) as resp:  # noqa: S310 - https, hub-allowlisted host
        return resp.read()


def _urllib_model_post(url: str, headers: dict[str, str], body: bytes) -> bytes:
    """Chat-only transport; bound connect and read separately, with no hidden retries.

    The read timeout is recomputed on each HTTP request, the one-time credential refresh
    included. The embedding transport above has its own fixed timeout.
    """
    pool = urllib3.PoolManager()
    try:
        response = pool.request(
            "POST", url, headers=headers, body=body, retries=False,
            timeout=urllib3.Timeout(connect=MODEL_CONNECT_TIMEOUT_S, read=_model_read_timeout()),
        )
        if response.status >= 400:
            raise HTTPError(
                url, response.status, "model request refused", response.headers,
                BytesIO(response.data),
            )
        return response.data
    finally:
        pool.clear()


_EMBEDDERS: dict[str, Any] = {}


def _with_temperature_fallback(chat: Any, run: Callable[[bool], str]) -> str:
    """``run(send_temperature)`` — one extraction call. The field is sent
    only while ``chat.temperature`` is True (the message block's catalog capability). A 400
    that names the field (`is_temperature_rejection`) is retried ONCE
    without it and the chat object remembers the downgrade for the rest of the container's life,
    so the other calls of the same extraction do not meet the 400 again. Every other error
    propagates unchanged to the size / validation classifiers."""
    if not chat.temperature:
        return run(False)
    try:
        return run(True)
    except Exception as exc:  # noqa: BLE001 — classified; only a temperature refusal is retried
        if not is_temperature_rejection(exc):
            raise
        logger.warning(
            "memory_extract: model %s rejected the temperature field (%s) — retrying once "
            "without it; the catalog row's temperature capability is wrong for this model",
            chat.model_id, _error_reason(exc),
        )
        chat.temperature = False
        return run(False)


class OpenAIChat:
    """``POST {base_url}/chat/completions`` on an OpenAI-compatible provider — the extraction
    twin of `OpenAIEmbedder` (stdlib only; the key is a header argument, never logged or in
    the environment). Returns the first choice's text; a list-of-parts content is joined."""

    def __init__(self, *, base_url: str, api_key: str, api_model_name: str,
                 post: Any = None, refresh_key: Callable[[], str] | None = None,
                 temperature: bool = False) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.model_id = api_model_name
        self.api_model_name = api_model_name
        self._headers = {"Authorization": f"Bearer {api_key}",
                         "Content-Type": "application/json"}
        self._post = post or _urllib_model_post
        self._refresh_key = refresh_key  # re-resolve the credential on 401 / 403
        self.temperature = bool(temperature)  # the block's capability

    _post_with_reauth = OpenAIEmbedder._post_with_reauth

    def converse_text(self, system: str, user: str) -> str:
        return _with_temperature_fallback(
            self, lambda send_temperature: self._converse_text(system, user, send_temperature))

    def _converse_text(self, system: str, user: str, send_temperature: bool) -> str:
        def call(tokens: int, read_timeout: float) -> tuple[str, str, dict[str, Any]]:
            payload: dict[str, Any] = {
                "model": self.api_model_name,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "max_tokens": tokens,
            }
            if send_temperature:
                payload["temperature"] = 0
            body = json.dumps(payload).encode("utf-8")
            data = json.loads(self._post_with_reauth(f"{self.base_url}/chat/completions", body))
            choices = data.get("choices") or []
            choice = choices[0] if choices else {}
            content = (choice.get("message") or {}).get("content")
            if isinstance(content, list):
                content = "\n".join(str(part.get("text", "")) for part in content
                                    if isinstance(part, dict))
            return str(content or ""), str(choice.get("finish_reason") or ""), {
                "outputTokens": (data.get("usage") or {}).get("completion_tokens"),
            }
        return _bounded_model_text(call, self.api_model_name)


_CHATS: dict[str, Any] = {}


def chat_model_for(body: dict[str, Any], deps: Deps) -> Any:
    """The extraction model this message names — its ``extract_model`` block is
    the hub's `memory_extract` role resolved to a catalog row (`embedding_backend.
    extract_model_block`): `OpenAIChat` through the row's own Identity provider (the
    `embedder_for` pattern, cached per block for the container's life). A message without
    the block (the role had no model when it was sent) names no model and is failed —
    nothing is built in to fall back to. The size handling wraps the model.
    The block's ``temperature`` (the catalog row's capability,
    `extract_model_block`) decides whether the chat sends `temperature: 0`; a block without
    the key sends none."""
    block = body.get("extract_model")
    if not isinstance(block, dict) or not block.get("model_id"):
        if deps.chat is not None:
            return deps.chat
        raise RuntimeError(
            "the message names no extraction model (no `extract_model` block): choose the "
            "memory_extract model on Settings → Model Providers → Model roles, then redeploy "
            "the agent that sent it"
        )
    if block.get("kind") != KIND_OPENAI_COMPATIBLE:
        raise RuntimeError(
            f"extract_model block of kind {block.get('kind')!r} cannot be served — only "
            "OpenAI-compatible providers exist; redeploy the agent that sent it"
        )
    temperature = bool(block.get("temperature", False))
    key = json.dumps(block, sort_keys=True)
    cached = _CHATS.get(key)
    if cached is not None:
        return cached
    if deps.control is None or deps.secrets is None:
        raise RuntimeError(
            "an extract_model block needs the Identity control and Secrets Manager clients "
            "(Deps.control / Deps.secrets)"
        )
    provider_name = str(block["credential_provider"])
    bearer = resolve_bearer(deps.control, deps.secrets, provider_name)
    control, secrets_client = deps.control, deps.secrets
    chat = OpenAIChat(base_url=str(block["base_url"]), api_key=bearer,
                      api_model_name=str(block["api_model_name"]), post=deps.http_post,
                      refresh_key=lambda: refresh_bearer(control, secrets_client, provider_name),
                      temperature=temperature)
    _CHATS[key] = chat
    return chat


def _chat(deps: Deps) -> Any:
    if deps.chat is None:  # every entry point resolves it first (`chat_model_for`)
        raise RuntimeError("no extraction model was resolved for this message")
    return deps.chat


def _chat_model_id(deps: Deps) -> str | None:
    """The extraction model id a failure line names (`ModelValidationFailure.model`)."""
    model = getattr(deps.chat, "model_id", None) if deps.chat is not None else None
    return str(model or "") or None


def embedder_for(body: dict[str, Any], deps: Deps) -> Any:
    """The embedder this message must use: built from its `embedding` descriptor,
    cached per descriptor for the life of the container. A message without one (no embedding
    model was registered when it was sent) names no model and is failed."""
    descriptor = body.get("embedding")
    if not isinstance(descriptor, dict) or not descriptor.get("model_id"):
        if deps.embedder is not None:
            return deps.embedder
        raise RuntimeError(
            "the message names no embedding model (no `embedding` descriptor): register an "
            "embedding model under Settings → Model Providers and choose it as the embedding "
            "model, then redeploy the agent that sent it"
        )
    if descriptor.get("kind") != KIND_OPENAI_COMPATIBLE:
        raise RuntimeError(
            f"embedding descriptor of kind {descriptor.get('kind')!r} cannot be served — only "
            "OpenAI-compatible providers exist; redeploy the agent that sent it"
        )
    key = json.dumps(descriptor, sort_keys=True)
    cached = _EMBEDDERS.get(key)
    if cached is not None:
        return cached
    if deps.control is None or deps.secrets is None:
        raise RuntimeError(
            "an embedding descriptor needs the Identity control and Secrets Manager clients "
            "(Deps.control / Deps.secrets)"
        )
    provider_name = str(descriptor["credential_provider"])
    bearer = resolve_bearer(deps.control, deps.secrets, provider_name)
    control, secrets_client = deps.control, deps.secrets
    embedder: Any = OpenAIEmbedder(
        base_url=str(descriptor["base_url"]), api_key=bearer,
        api_model_name=str(descriptor["api_model_name"]),
        dimension=descriptor.get("dimension"), max_chars=descriptor.get("max_chars"),
        post=deps.http_post,
        refresh_key=lambda: refresh_bearer(control, secrets_client, provider_name),
    )
    _EMBEDDERS[key] = embedder
    return embedder


def default_deps() -> Deps:
    """The only place this module constructs a boto3 client (never exercised
    in tests; everything else takes `Deps` so fakes can stand in)."""
    region = os.environ["AWS_REGION"]
    session = boto3.Session()
    control = session.client("bedrock-agentcore-control", region_name=region)
    secrets = session.client("secretsmanager", region_name=region)
    creds = session.get_credentials()
    os_http = OpenSearchHttp(
        os.environ["LAUNCHPAD_MEMORY_OS_ENDPOINT"],
        region,
        lambda: creds.get_frozen_credentials(),
    )
    return Deps(
        s3=session.client("s3"),
        opensearch=os_http,
        now=lambda: datetime.now(UTC),
        env={"context_events": CONTEXT_EVENTS, "max_prompt_chars": MAX_PROMPT_CHARS},
        control=control,
        secrets=secrets,
    )


# ----------------------------------------------------------------------------
# Small shared helpers
# ----------------------------------------------------------------------------

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _parse_json(text: str | None) -> Any | None:
    """Strip ```json fences and parse; `None` (never an exception) on failure —
    the caller treats that as "this strategy produced nothing usable"."""
    if text is None:
        return None
    cleaned = _CODE_FENCE_RE.sub("", text).strip()
    if not cleaned:
        return None
    try:
        return json.loads(cleaned)
    except ValueError:
        return None


def _record_id(store_id: str, namespace: str, text: str) -> str:
    return hashlib.sha1(f"{store_id}|{namespace}|{text.strip().lower()}".encode()).hexdigest()[:32]


# Job statuses that are not the end of the job. Their writes skip the per-request
# `refresh`: a `refresh=true` PUT forces a segment flush on the single
# t3.small node that is at the same moment bulk-indexing HNSW vectors, and the hub's
# detail poll does not need to see `IN_PROGRESS` within the same second. Terminal writes
# (`COMPLETE`/`COMPLETED`/`FAILED`/`SKIPPED`) keep `refresh=True` so the hub's next poll
# sees the finished job promptly.
NON_TERMINAL_JOB_STATUSES = frozenset({"STARTING", "IN_PROGRESS"})


def _job(deps: Deps, job_id: str, **fields: Any) -> dict[str, Any]:
    """Upsert the job document by id — this is what makes re-delivery idempotent:
    the same `job_id` always resolves to the same document, never a new row."""
    current = deps.opensearch.get_doc(JOBS_INDEX, job_id) or {}
    now_iso = deps.now().isoformat()
    merged = {**current, **fields, "job_id": job_id, "updated_at": now_iso}
    merged.setdefault("created_at", now_iso)
    refresh = merged.get("status") not in NON_TERMINAL_JOB_STATUSES
    deps.opensearch.put_doc(JOBS_INDEX, job_id, merged, refresh=refresh)
    return merged


def _job_soft(deps: Deps, job_id: str, **fields: Any) -> dict[str, Any] | None:
    """`_job` that never raises: the bookkeeping write that follows the work —
    FAILED next to a `RetryableError` already on its way out, the terminal COMPLETED after
    every record is in the index — must not turn the outcome into a raw exception
    `lambda_handler` would classify as poison (acked and dropped). The failure is logged
    with the exception type only; `None` says the row was not written."""
    try:
        return _job(deps, job_id, **fields)
    except Exception as exc:  # noqa: BLE001 — bookkeeping is best-effort by contract
        logger.warning(
            "job %s: status write %r failed (%s) — the row is stale, the outcome stands",
            job_id, fields.get("status"), type(exc).__name__,
        )
        return None


_TRANSIENT_OS_STATUSES = frozenset({429, 502, 503, 504})


def _is_transient(exc: BaseException) -> bool:
    """The transport / overload family a redelivery can outlive: an
    `OpenSearchError` whose status is a throttle or a 5xx gateway / unavailable answer, a
    urllib3 / socket failure the retrying pool gave up on, a botocore read timeout or an
    endpoint that could not be reached. Anything else — a 4xx the content caused, a
    `ValueError` in the body — stays poison."""
    if type(exc).__name__ == OpenSearchError.__name__:
        # by name + `status`: the hub's tests raise the shape
        # from `app.services.opensearch_http`, this Lambda's sibling copy is another class
        return getattr(exc, "status", None) in _TRANSIENT_OS_STATUSES
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "")) in _TRANSIENT_AWS_CODES
    if isinstance(exc, HTTPError):
        # an OpenAI-compatible provider's 4xx is the request's fault (poison /
        # permanent), only 408 / 429 and a 5xx are a redelivery
        return exc.code in (408, 429) or exc.code >= 500
    return isinstance(exc, (urllib3.exceptions.HTTPError, OSError, BotoCoreError))


_TRANSIENT_AWS_CODES = frozenset({
    "ThrottlingException", "Throttling", "TooManyRequestsException", "SlowDown",
    "ServiceUnavailable", "InternalError", "InternalServerException", "RequestTimeout",
})


def has_assistant_answer(event: dict[str, Any]) -> bool:
    """The event carries non-empty ASSISTANT text. The event of a failed turn may be
    the USER question plus an ASSISTANT part with text "" — such an event
    is never extracted, nor shown to the model as context."""
    for part in event.get("payload", []):
        conv = part.get("conversational") or {}
        text = (conv.get("content") or {}).get("text")
        if conv.get("role") == "ASSISTANT" and isinstance(text, str) and text.strip():
            return True
    return False


def _transcript(events: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for event in events:
        if not has_assistant_answer(event):
            continue  # an unanswered question is never handed to the model
        for part in event.get("payload", []):
            conv = part.get("conversational")
            if not conv:
                continue
            role = conv.get("role", "")
            text = (conv.get("content") or {}).get("text", "")
            lines.append(f"{role}: {text}")
    return "\n".join(lines)


def _previous_events(deps: Deps, bucket: str, event_key: str, limit: int) -> list[dict[str, Any]]:
    """Up to `limit` events strictly before `event_key`, in the same session's
    `events/` prefix, oldest-dropped-first. Keys are lexically sortable by
    construction (`opensearch_http.event_key`); `parse_event_key` is used purely
    as a defensive filter against any non-event key under the prefix."""
    if limit <= 0:
        return []
    prefix = event_key.rsplit("/", 1)[0] + "/"
    keys: list[str] = []
    for page in deps.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            name = obj["Key"].rsplit("/", 1)[-1]
            if parse_event_key(name) is not None:
                keys.append(obj["Key"])
    keys.sort()
    prior = [key for key in keys if key < event_key][-limit:]
    events: list[dict[str, Any]] = []
    for key in prior:
        try:
            events.append(json.loads(deps.s3.get_object(Bucket=bucket, Key=key)["Body"].read()))
        except ClientError:
            continue
    return events


def _truncate(text: str, max_chars: int) -> str:
    keep = max(0, int(max_chars) - len(_TRUNCATION_MARKER))
    return text[:keep] + _TRUNCATION_MARKER


def fit_transcript(
    context: list[dict[str, Any]], event: dict[str, Any], max_chars: int
) -> tuple[str, dict[str, Any]]:
    """The transcript of ``context + [event]`` fitted to ``max_chars``: the
    OLDEST context events are dropped first, one at a time, until it fits; a turn that alone
    exceeds the budget is truncated (head kept, a marker appended). Returns the transcript and
    `{context_events, dropped, truncated, chars}`."""
    kept = list(context)
    dropped = 0
    transcript = _transcript([*kept, event])
    while len(transcript) > max_chars and kept:
        kept.pop(0)
        dropped += 1
        transcript = _transcript([*kept, event])
    truncated = False
    if len(transcript) > max_chars:
        transcript = _truncate(transcript, max_chars)
        truncated = True
    return transcript, {"context_events": len(kept), "dropped": dropped,
                        "truncated": truncated, "chars": len(transcript)}


class _Prompt:
    """The transcript the model calls of one extraction share, with ONE shrink in reserve."""

    def __init__(self, context: list[dict[str, Any]], event: dict[str, Any], max_chars: int,
                 warnings: list[str]) -> None:
        self.event = event
        self.max_chars = int(max_chars)
        self.warnings = warnings
        self.shrunk = False
        self.transcript, fit = fit_transcript(context, event, self.max_chars)
        self.fit = fit
        if fit["dropped"] or fit["truncated"]:
            warnings.append(
                f"prompt fitted to {self.max_chars} chars before the model calls: "
                f"{fit['dropped']} context event(s) dropped"
                + (", the turn truncated" if fit["truncated"] else "")
            )

    def shrink(self, reason: str) -> bool:
        """Drop every context event and halve the turn's text — once. False when spent."""
        if self.shrunk:
            return False
        self.shrunk = True
        budget = max(MIN_PROMPT_CHARS, min(self.max_chars, len(self.transcript)) // 2)
        self.transcript, self.fit = fit_transcript([], self.event, budget)
        self.warnings.append(
            f"the model refused the prompt size ({reason}); retried once with the context "
            f"dropped and the turn cut to {self.fit['chars']} chars"
        )
        return True


def _call_with_shrink(prompt: _Prompt, call: Callable[[str], Any]) -> Any:
    """``call(transcript)`` — one model call (the candidate embedding or an extraction) on the
    prompt's current transcript. A size refusal (`is_input_too_long`) shrinks the prompt ONCE
    and retries the same call; a refusal after that is PERMANENT (`InputTooLongError`). Every
    other error propagates unchanged."""
    try:
        return call(prompt.transcript)
    except Exception as exc:  # noqa: BLE001 — classified, re-raised unless a size refusal
        if not is_input_too_long(exc):
            raise
        reason = _error_reason(exc)
        if not prompt.shrink(reason):
            raise InputTooLongError(reason) from exc
        logger.warning("memory_extract: model refused the prompt size (%s) — retrying once "
                       "with %d chars", reason, len(prompt.transcript))
        try:
            return call(prompt.transcript)
        except Exception as again:  # noqa: BLE001
            if is_input_too_long(again):
                raise InputTooLongError(_error_reason(again)) from again
            raise


# ----------------------------------------------------------------------------
# memory_extract — merge strategy v2 helpers
# ----------------------------------------------------------------------------


def _candidates(
    deps: Deps, embedder: Any, store_id: str, namespace: str, transcript: str
) -> dict[str, dict[str, Any]]:
    """The actor's nearest ACTIVE records in `namespace` (by similarity to the transcript),
    keyed by a short alias `c1..cN` the model can quote back; each value keeps `_id` and
    `embedding`. Empty when the namespace holds nothing yet."""
    if not transcript.strip():
        return {}
    hits = deps.opensearch.knn_search(
        MEMORY_INDEX, embedder.embed(transcript), CANDIDATE_K,
        [{"term": {"store_id": store_id}}, {"term": {"namespace": namespace}},
         active_record_filter()],
        include_embedding=True,
    )
    return {f"c{i + 1}": hit for i, hit in enumerate(hits)}


def _merge_user_message(candidates: dict[str, dict[str, Any]], transcript: str) -> str:
    existing = [{"id": alias, **_item_fields(hit.get("text") or "")}
                for alias, hit in candidates.items()]
    return (
        "EXISTING:\n" + json.dumps(existing, ensure_ascii=False)
        + "\n\nCONVERSATION:\n" + transcript
    )


def _item_fields(stored_text: str) -> dict[str, Any]:
    """A stored record text as the item fields the prompt describes: a JSON object stays
    an object (preferences), anything else is `{"text": ...}`."""
    try:
        value = json.loads(stored_text)
    except ValueError:
        value = None
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if k in ("preference", "category", "text")}
    return {"text": stored_text}


def _normalize_item(item: Any) -> dict[str, Any]:
    """Accept the `{op, target_id, confidence, …fields}` shape and the shapes without `op`
    (a bare string; `{"preference", "category"}`) — a model that answers without `op`
    still adds."""
    if isinstance(item, str):
        return {"op": "add", "text": item, "target_id": None, "confidence": DEFAULT_CONFIDENCE}
    if not isinstance(item, dict):
        return {"op": "noop"}
    op = str(item.get("op") or "add").strip().lower()
    if op not in ("add", "update", "supersede", "delete", "noop"):
        op = "add"
    # a retraction must STATE its confidence — an absent value reads as 0 for
    # `delete` (so it fails the DELETE_MIN_CONFIDENCE floor → noop + warning); the other
    # ops keep the 0.8 default.
    fallback = 0.0 if op == "delete" else DEFAULT_CONFIDENCE
    try:
        confidence = min(max(float(item.get("confidence", fallback)), 0.0), 1.0)
    except (TypeError, ValueError):
        confidence = fallback
    target = item.get("target_id")
    return {
        **item, "op": op, "confidence": confidence,
        "target_id": str(target) if isinstance(target, str | int) and target != "" else None,
    }


def _item_text(strategy: str, item: dict[str, Any]) -> str:
    """The record text an item stores: facts are plain strings, preferences keep the
    JSON object shape `{"preference", "category"}` (what the console decodes)."""
    if strategy == "user_preference" and isinstance(item.get("preference"), str):
        fields = {"preference": item["preference"]}
        if isinstance(item.get("category"), str) and item["category"].strip():
            fields["category"] = item["category"]
        return json.dumps(fields, ensure_ascii=False)
    text = item.get("text")
    if isinstance(text, str):
        return text.strip()
    if strategy == "user_preference":
        return ""
    return json.dumps(item.get("fact"), ensure_ascii=False) if item.get("fact") else ""


def _nearest(
    deps: Deps, store_id: str, namespace: str, vector: list[float]
) -> tuple[dict[str, Any] | None, float]:
    top = deps.opensearch.knn_search(
        MEMORY_INDEX, vector, 1,
        [{"term": {"store_id": store_id}}, {"term": {"namespace": namespace}},
         active_record_filter()],
        include_embedding=True,
    )
    if not top:
        return None, 0.0
    return top[0], cosine(vector, top[0]["embedding"])


def _new_record(
    base_doc: dict[str, Any], strategy: str, namespace: str, text: str, vector: list[float],
    event_id: str, now_iso: str, confidence: float, last_op: str, **extra: Any,
) -> dict[str, Any]:
    return {
        **base_doc, "namespace": namespace, "strategy": strategy, "text": text,
        "embedding": vector, "created_at": now_iso, "updated_at": now_iso,
        "source_event_ids": [event_id], "confidence": confidence, "last_op": last_op,
        **extra,
    }


def _apply_op(
    deps: Deps, embedder: Any, strategy: str, namespace: str, item: dict[str, Any],
    candidates: dict[str, dict[str, Any]], base_doc: dict[str, Any], event_id: str,
    now_iso: str, counts: dict[str, int], warnings: list[str],
) -> None:
    """One model operation → zero or one index write. Decision table:
    nearest active record at cosine ≥ 0.92 → duplicate (noop); `delete` needs a candidate
    target and confidence ≥ 0.6 → soft `deleted_at`; `update` / `supersede` need a
    candidate target (else they degrade to `add`): update rewrites text + embedding in
    place (same id, `updated_at` bumped), supersede writes a new record and marks the target
    `superseded_by` in one bulk request; in the gray zone 0.75–0.92 the model's choice
    stands; `add` below."""
    op = item["op"]
    store_id = base_doc["store_id"]
    target = candidates.get(item.get("target_id") or "")
    if op == "noop":
        counts["noops"] += 1
        return
    if op == "delete":
        if target is None or item["confidence"] < DELETE_MIN_CONFIDENCE:
            counts["noops"] += 1
            warnings.append(f"{strategy}: delete without a known target or confidence — ignored")
            return
        deps.opensearch.update_doc(
            MEMORY_INDEX, target["_id"],
            {"deleted_at": now_iso, "updated_at": now_iso, "last_op": "delete",
             "source_event_ids": [*target.get("source_event_ids", []), event_id]},
            refresh=False,
        )
        counts["deletes"] += 1
        return
    text = _item_text(strategy, item)
    if not text:
        return
    vector = embedder.embed(text)
    # the dedupe decision is made on a STRONG read. The candidate read before the
    # model call and this nearest-record check are k-NN searches, which see only refreshed
    # segments: a record another extraction of the same actor wrote with `refresh=False`
    # seconds ago (SQS delivers two turns of one actor concurrently) is invisible to both,
    # and the near-duplicate would be added. One `_refresh` right before the re-check makes
    # every write that has landed visible; the remaining window (a write that lands between
    # this check and ours) is the per-actor serialisation memory-backend.md leaves open.
    deps.opensearch.request("POST", f"/{MEMORY_INDEX}/_refresh")
    nearest, similarity = _nearest(deps, store_id, namespace, vector)
    if nearest is not None and similarity >= DEDUPE_COSINE:
        counts["duplicates"] += 1
        _finish_half_written_supersede(deps, nearest, now_iso, counts)
        return
    if op in ("update", "supersede") and target is None:
        op = "add"  # the model named nothing it saw — a new fact, not a rewrite
    if op == "add" and nearest is not None and similarity >= MERGE_GRAY_ZONE_LOW:
        pass  # gray zone: the model chose `add`; its decision stands
    if op == "update":
        kept = {k: v for k, v in target.items() if k not in ("_id", "_score")}
        deps.opensearch.put_doc(
            MEMORY_INDEX, target["_id"],
            {**kept, "text": text, "embedding": vector, "updated_at": now_iso,
             "confidence": item["confidence"], "last_op": "update",
             "source_event_ids": [*kept.get("source_event_ids", []), event_id]},
            refresh=False,
        )
        counts["updates"] += 1
        return
    new_id = _record_id(store_id, namespace, text)
    if op == "supersede":
        if new_id == target["_id"]:
            counts["duplicates"] += 1  # same normalized text as the target
            return
        # the successor and the retired target travel in ONE `_bulk` request —
        # two separate writes would leave both ACTIVE (the successor naming a target with no
        # `superseded_by`) when a fault or a process death lands between them. The
        # candidate hit carries the target's full source (embedding included), so the
        # retired copy is a lossless re-index; the request either fails before either item
        # is applied or applies both (an item-level error is an OpenSearchError → retry).
        retired = {k: v for k, v in target.items() if k not in ("_id", "_score")}
        deps.opensearch.bulk(
            MEMORY_INDEX,
            [
                (new_id, _new_record(base_doc, strategy, namespace, text, vector, event_id,
                                     now_iso, item["confidence"], "supersede",
                                     supersedes=[target["_id"]])),
                (target["_id"], {**retired, "superseded_by": new_id, "superseded_at": now_iso}),
            ],
            refresh=False,
        )
        counts["supersedes"] += 1
        return
    deps.opensearch.put_doc(
        MEMORY_INDEX, new_id,
        _new_record(base_doc, strategy, namespace, text, vector, event_id, now_iso,
                    item["confidence"], "add"),
        refresh=False,
    )
    counts["facts" if strategy == "semantic" else "preferences"] += 1


def _finish_half_written_supersede(
    deps: Deps, successor: dict[str, Any], now_iso: str, counts: dict[str, int],
) -> None:
    """A replay converges. The duplicate branch found `successor` — a record that
    already carries this text. If its `supersedes` list names a record that is still ACTIVE,
    the pair is half-written (a partial item failure inside the one bulk request, or an
    index that holds a pair written as two separate requests, the second of which never
    landed): the earlier attempt's intent — retire that record — is applied now, so exactly one
    record of the pair stays active. The replayed op itself was deduped (the successor is the
    nearest record), which is why nothing else would ever repair the pair: on replay the model
    sees the successor as a candidate and names it (self-supersede guard → noop) or names the
    original (dedupe → noop) — either way the original would stay active for good. Only a record
    the successor already claims is touched; the "duplicate, nothing written" rule for an
    unrelated near-duplicate is unchanged."""
    successor_id = successor["_id"]
    for member in successor.get("supersedes") or []:
        if not member or member == successor_id:
            continue
        doc = deps.opensearch.get_doc(MEMORY_INDEX, member)
        if doc is None or doc.get("superseded_by"):
            continue
        deps.opensearch.update_doc(
            MEMORY_INDEX, member,
            {"superseded_by": successor_id, "superseded_at": now_iso}, refresh=False,
        )
        counts["supersedes"] += 1


def _write_summary(
    deps: Deps, embedder: Any, namespace: str, summary: str, base_doc: dict[str, Any],
    event_id: str, now_iso: str, **extra: Any,
) -> None:
    """Upsert the one summary document of `namespace` (session or actor) — `created_at`
    survives a rewrite, `updated_at` moves."""
    doc_id = summary_record_id(base_doc["store_id"], namespace)
    existing = deps.opensearch.get_doc(MEMORY_INDEX, doc_id) or {}
    deps.opensearch.put_doc(
        MEMORY_INDEX, doc_id,
        {
            **base_doc, "namespace": namespace, "strategy": "summarization",
            "text": json.dumps({"summary": summary}, ensure_ascii=False),
            "embedding": embedder.embed(summary),
            "created_at": existing.get("created_at") or now_iso, "updated_at": now_iso,
            "source_event_ids": [event_id], "confidence": 1.0,
            "last_op": "update" if existing else "add",
            **extra,
        },
        refresh=False,
    )


def _active_count(deps: Deps, filters: list[dict[str, Any]]) -> int:
    out = deps.opensearch.search(
        MEMORY_INDEX,
        {"query": {"bool": {"filter": filters}}, "size": 0, "track_total_hits": True},
    )
    return int(out["hits"]["total"]["value"])


def _consolidate(
    deps: Deps, embedder: Any, strategy: str, namespace: str, cap: int,
    base_doc: dict[str, Any], event_id: str, now_iso: str, counts: dict[str, int],
    warnings: list[str],
) -> None:
    """Cap + re-summarization: when the actor holds more ACTIVE records in `namespace` than
    `cap`, take the oldest (≤ CONSOLIDATE_MAX_RECORDS) and ask the model to merge them; every
    merged group becomes one new record superseding its members. One bounded pass per
    event — a namespace far over its cap converges over the next extractions."""
    store_id = base_doc["store_id"]
    filters = [{"term": {"store_id": store_id}}, {"term": {"namespace": namespace}},
               active_record_filter()]
    total = _active_count(deps, filters)
    if total <= cap:
        return
    take = min(CONSOLIDATE_MAX_RECORDS, max(4, 2 * (total - cap)), total)
    hits = deps.opensearch.search(
        MEMORY_INDEX,
        {"query": {"bool": {"filter": filters}},
         "sort": [{"created_at": {"order": "asc"}}], "size": take,
         "_source": {"excludes": ["embedding"]}},
    )["hits"]["hits"]
    records = {f"r{i + 1}": {"_id": h["_id"], **h["_source"]} for i, h in enumerate(hits)}
    if len(records) < 2:
        return
    listing = [{"id": alias, **_item_fields(r.get("text") or "")} for alias, r in records.items()]
    raw = _chat(deps).converse_text(CONSOLIDATE_PROMPT, json.dumps(listing, ensure_ascii=False))
    groups = _parse_json(raw)
    if not isinstance(groups, list):
        warnings.append(f"{strategy}: consolidation output unparseable")
        return
    used: set[str] = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        ids = [str(i) for i in (group.get("merges") or []) if str(i) in records
               and str(i) not in used]
        text = _item_text(strategy, _normalize_item(group))
        if len(ids) < 2 or not text:
            continue
        used.update(ids)
        members = [records[i]["_id"] for i in ids]
        confidence = _normalize_item(group)["confidence"]
        new_id = _record_id(store_id, namespace, text)
        sources = sorted({e for i in ids for e in records[i].get("source_event_ids", [])})
        deps.opensearch.put_doc(
            MEMORY_INDEX, new_id,
            _new_record(base_doc, strategy, namespace, text, embedder.embed(text), event_id,
                        now_iso, confidence, "consolidate", supersedes=members,
                        source_event_ids=[*sources, event_id]),
            refresh=False,
        )
        for member in members:
            if member != new_id:
                deps.opensearch.update_doc(
                    MEMORY_INDEX, member, {"superseded_by": new_id, "superseded_at": now_iso},
                    refresh=False,
                )
        counts["consolidated"] += len(members)


def _expire(
    deps: Deps, store_id: str, actor_id: str, ttl_days: int | None, now_iso: str,
    counts: dict[str, int],
) -> None:
    """Soft TTL: mark ACTIVE records of the actor older than `ttl_days` (by `updated_at`,
    else `created_at`) `expired_at` — at most EXPIRE_MAX_PER_EVENT per event, never the
    rolling actor summary, never a hard delete. The hub hides them on read regardless."""
    fresh = ttl_cutoff_filter(datetime.fromisoformat(now_iso), ttl_days)
    if fresh is None:
        return
    hits = deps.opensearch.search(
        MEMORY_INDEX,
        {"query": {"bool": {
            "filter": [{"term": {"store_id": store_id}}, {"term": {"actor_id": actor_id}},
                       active_record_filter()],
            "must_not": [fresh, {"term": {"namespace": actor_summary_namespace(actor_id)}}],
        }}, "sort": [{"created_at": {"order": "asc"}}], "size": EXPIRE_MAX_PER_EVENT,
         "_source": {"excludes": ["embedding"]}},
    )["hits"]["hits"]
    for hit in hits:
        deps.opensearch.update_doc(MEMORY_INDEX, hit["_id"], {"expired_at": now_iso}, refresh=False)
    counts["expired"] += len(hits)


def _roll_actor_summary(
    deps: Deps, embedder: Any, store_id: str, actor_id: str, interval: int,
    base_doc: dict[str, Any], event_id: str, now_iso: str, counts: dict[str, int],
    warnings: list[str],
) -> None:
    """Every `interval` completed extractions of the actor (this one included), rewrite
    `/summaries/{actorId}/_actor` from the newest session summaries (≤ ACTOR_SUMMARY_SOURCES)
    in ≤ ACTOR_SUMMARY_MAX_WORDS words."""
    completed = deps.opensearch.search(
        JOBS_INDEX,
        {"query": {"bool": {"filter": [
            {"term": {"kind": "memory_extract"}}, {"term": {"store_id": store_id}},
            {"term": {"actor_id": actor_id}}, {"term": {"status": "COMPLETED"}},
        ]}}, "size": 0, "track_total_hits": True},
    )["hits"]["total"]["value"]
    if (int(completed) + 1) % max(interval, 1) != 0:
        return
    namespace = actor_summary_namespace(actor_id)
    hits = deps.opensearch.search(
        MEMORY_INDEX,
        {"query": {"bool": {
            "filter": [{"term": {"store_id": store_id}}, {"term": {"actor_id": actor_id}},
                       {"term": {"strategy": "summarization"}},
                       {"prefix": {"namespace": f"/summaries/{actor_id}/"}},
                       active_record_filter()],
            "must_not": [{"term": {"namespace": namespace}}],
        }}, "sort": [{"created_at": {"order": "desc"}}], "size": ACTOR_SUMMARY_SOURCES,
         "_source": {"excludes": ["embedding"]}},
    )["hits"]["hits"]
    summaries: list[str] = []
    for hit in hits:
        try:
            value = json.loads(hit["_source"].get("text") or "")
        except ValueError:
            value = None
        text = value.get("summary") if isinstance(value, dict) else hit["_source"].get("text")
        if isinstance(text, str) and text.strip():
            summaries.append(text.strip())
    if not summaries:
        return
    rolled = _chat(deps).converse_text(
        ACTOR_SUMMARY_PROMPT, "\n".join(f"- {s}" for s in summaries)).strip()
    if not rolled:
        warnings.append("actor summary: empty model output")
        return
    words = rolled.split()
    if len(words) > ACTOR_SUMMARY_MAX_WORDS:
        rolled = " ".join(words[:ACTOR_SUMMARY_MAX_WORDS])
    _write_summary(
        deps, embedder, namespace, rolled, base_doc, event_id, now_iso,
        metadata={"kind": "actor_summary", "sources": len(summaries)},
    )
    counts["actor_summary"] = 1


# ----------------------------------------------------------------------------
# memory_extract
# ----------------------------------------------------------------------------


class ModelResolutionError(RuntimeError):
    """The message's embedding / extraction row could not be turned into a
    client (an Identity provider or secret that does not exist, a refused read, a descriptor
    without the clients) — PERMANENT: the job is FAILED with `failure_code: model_resolution`
    and the message dropped; a transient fault on the way stays a redelivery."""


def _resolve_or_fail(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — classified
        if _is_transient(exc):
            raise
        raise ModelResolutionError(f"model_resolution: {_error_reason(exc)}") from exc


STOP_MARK = "stopping.json"
STOPPED_SKIP_CODE = "turn_stopped"


def _stop_in_flight(deps: Deps, bucket: str, event_key: str) -> str | None:
    """Is this event one the console may be about to take back?

    "Stop generating" ends a turn on the page at once; the agent's environment runs for
    about ten seconds more, and an answer finished in that time is recorded as usual — its
    event lands here although the person never saw the answer's end. While the console ends
    the environment it keeps a mark beside the session's events
    (`…/session_<id>/stopping.json`, `{"cut", "until"}`: `app/services/stopped_record.py`);
    afterwards it removes every object written from `cut` on, and then the mark.

    Returns the reason when the mark is there, has not run out (`until`: a console that
    died leaves a mark behind, and that must not switch the conversation's extraction off)
    and the event's own time is at or after `cut`. An event from before the cut — an
    earlier, ordinary turn still in the queue — is extracted now. No mark, a mark that
    cannot be parsed or may not be read, or an event key without a time: `None`. Any other
    S3 failure is raised, and the message redelivered."""
    head, sep, name = event_key.rpartition("/events/")
    if not sep:
        return None
    written = parse_event_key(name)
    if written is None:
        return None
    try:
        raw = deps.s3.get_object(Bucket=bucket, Key=f"{head}/{STOP_MARK}")["Body"].read()
    except ClientError as exc:
        if _is_missing_s3(exc):
            return None
        if exc.response.get("Error", {}).get("Code") in ("AccessDenied", "403"):
            # a role that may not list the bucket is answered 403 for a key that does not
            # exist: that must not stop every extraction — the mark is then not honoured
            logger.warning("stop mark beside %s cannot be read (access denied) — ignored",
                           event_key)
            return None
        raise
    try:
        mark = json.loads(raw)
        cut = datetime.fromisoformat(str(mark["cut"]))
        until = datetime.fromisoformat(str(mark["until"]))
    except (ValueError, KeyError, TypeError):
        logger.warning("stop mark beside %s is unreadable — ignored", event_key)
        return None
    if deps.now() >= until or written < cut:
        return None
    return ("the turn was stopped by its sender and the console is taking back what the "
            "agent wrote after the stop — not extracted now, redelivered")


def process_memory_extract(body: dict[str, Any], deps: Deps) -> dict[str, Any]:
    event_key = body["event_key"]
    store_id = body["store_id"]
    actor_id = body["actor_id"]
    session_id = body["session_id"]
    bucket = body.get("bucket") or os.environ.get("LAUNCHPAD_MEMORY_BUCKET", "")
    job_id = "ex" + hashlib.sha1(event_key.encode()).hexdigest()[:16]

    base = {
        "kind": "memory_extract",
        "store_id": store_id,
        "workspace_id": body.get("workspace_id"),
        "actor_id": actor_id,
        "session_id": session_id,
        "strategy_ids": list(EXTRACTED_STRATEGIES),
    }
    # nothing has been extracted yet, so a jobs-index fault here — the idempotency
    # read or the IN_PROGRESS / SKIPPED upsert — is a plain redelivery, never the raw
    # exception `lambda_handler` would ack as poison.
    try:
        existing = deps.opensearch.get_doc(JOBS_INDEX, job_id)
        if existing and existing.get("status") == "COMPLETED":
            return {"job_id": job_id, "status": "COMPLETED", "skipped": "already completed"}
        if not body.get("long_term", True):
            _job(deps, job_id, status="SKIPPED", **base)
            return {"job_id": job_id, "status": "SKIPPED"}
        # an event written while its turn's stop is being settled waits for that
        stopped = _stop_in_flight(deps, bucket, event_key)
        if stopped:
            _job(deps, job_id, status="SKIPPED", skip_code=STOPPED_SKIP_CODE,
                 skip_reason=stopped, **base)
        else:
            # a message that waited for a stop and whose event was kept starts over clean
            waited = ({"skip_code": None, "skip_reason": None}
                      if (existing or {}).get("skip_code") == STOPPED_SKIP_CODE else {})
            _job(deps, job_id, status="IN_PROGRESS", **waited, **base)
    except Exception as exc:  # noqa: BLE001 — before any work: redeliver
        raise RetryableError(
            f"job bookkeeping unavailable before extraction: {type(exc).__name__}"
        ) from exc
    if stopped:
        raise TurnStopped(stopped)
    warnings: list[str] = []
    try:
        # resolved INSIDE the bookkeeping — a failure marks the job, not just the log
        embedder = _resolve_or_fail(lambda: embedder_for(body, deps))  # the embedding row
        deps = replace(deps, chat=_resolve_or_fail(lambda: chat_model_for(body, deps)))
        try:
            event = json.loads(deps.s3.get_object(Bucket=bucket, Key=event_key)["Body"].read())
        except ClientError as exc:
            if _is_missing_s3(exc):
                if (existing or {}).get("skip_code") == STOPPED_SKIP_CODE:
                    # this message waited for a stop to be settled, and the console
                    # took the event back — the turn's sender stopped it. Not a failure.
                    reason = ("the turn was stopped by its sender; what the agent wrote "
                              "after the stop was removed — nothing to extract")
                    _job_soft(deps, job_id, status="SKIPPED", skip_code=STOPPED_SKIP_CODE,
                              skip_reason=reason)
                    raise DroppedMessage(reason) from exc
                # the agent (and with it its memory snapshots) was deleted after the
                # turn was enqueued — nothing to extract, nothing a retry could recover
                reason = (
                    f"event {event_key} is gone (agent or its memory snapshots deleted) — "
                    "message dropped"
                )
                _job_soft(deps, job_id, status="FAILED", failure_reason=reason)
                raise DroppedMessage(reason) from exc
            _job_soft(
                deps, job_id, status="FAILED",
                failure_reason=f"event {event_key} unreadable: {exc}",
            )
            raise RetryableError(str(exc)) from exc

        if not has_assistant_answer(event):
            # deterministic guard — no assistant answer, no model call, no record
            reason = "no assistant answer in the turn (failed or empty) — nothing to extract"
            _job_soft(deps, job_id, status="SKIPPED", skip_reason=reason, warnings=warnings)
            return {"job_id": job_id, "status": "SKIPPED", "skipped": reason}

        context = _previous_events(deps, bucket, event_key, deps.env["context_events"])
        # fitted BEFORE any model call; one shrink in reserve for a size refusal
        prompt = _Prompt(context, event, int(deps.env.get("max_prompt_chars", MAX_PROMPT_CHARS)),
                         warnings)

        merge = normalize_merge_settings(body.get("merge"))
        counts = {
            "facts": 0, "preferences": 0, "summaries": 0, "duplicates": 0,
            "updates": 0, "supersedes": 0, "deletes": 0, "noops": 0,
            "consolidated": 0, "expired": 0, "actor_summary": 0,
        }
        now_iso = deps.now().isoformat()
        base_doc = {
            "store_id": store_id,
            "workspace_id": body.get("workspace_id"),
            "actor_id": actor_id,
            "session_id": None,
            "metadata": {},
        }

        # All core model reads finish before applying operations. A bounded output retry or
        # a deadline failure cannot replay an already-applied earlier strategy's mutations.
        plans: list[tuple[str, str, list[Any], dict[str, dict[str, Any]]]] = []
        for strategy, system_prompt, namespace in (
            ("semantic", FACTS_PROMPT, f"/facts/{actor_id}"),
            ("user_preference", PREFERENCES_PROMPT, f"/preferences/{actor_id}"),
        ):
            candidates = _call_with_shrink(
                prompt, lambda t, ns=namespace: _candidates(deps, embedder, store_id, ns, t))
            raw = _call_with_shrink(
                prompt, lambda t, sp=system_prompt, c=candidates: _chat(deps).converse_text(
                    sp, _merge_user_message(c, t)))
            items = _parse_json(raw)
            if not isinstance(items, list):
                warnings.append(f"{strategy}: unparseable model output")
                continue
            plans.append((strategy, namespace, items[:MAX_ITEMS_PER_STRATEGY], candidates))

        summary = _call_with_shrink(
            prompt, lambda t: _chat(deps).converse_text(SUMMARY_PROMPT, t)).strip()
        for strategy, namespace, items, candidates in plans:
            for item in items:
                _apply_op(
                    deps, embedder, strategy, namespace, _normalize_item(item), candidates,
                    base_doc, event["eventId"], now_iso, counts, warnings,
                )
        if summary:
            namespace = f"/summaries/{actor_id}/{session_id}"
            _write_summary(
                deps, embedder, namespace, summary, {**base_doc, "session_id": session_id},
                event["eventId"], now_iso,
            )
            counts["summaries"] = 1

        # Merge strategy v2 — bounded housekeeping, one pass per event:
        for strategy, namespace, cap_key in (
            ("semantic", f"/facts/{actor_id}", "max_facts_per_actor"),
            ("user_preference", f"/preferences/{actor_id}", "max_preferences_per_actor"),
        ):
            try:
                _consolidate(
                    deps, embedder, strategy, namespace, int(merge[cap_key]), base_doc,
                    event["eventId"], now_iso, counts, warnings,
                )
            except (ExtractionDeadlineError, ModelOutputTruncatedError) as exc:
                warnings.append(f"{strategy}: optional consolidation skipped: {exc}")
        _expire(deps, store_id, actor_id, merge["long_term_ttl_days"], now_iso, counts)
        try:
            _roll_actor_summary(
                deps, embedder, store_id, actor_id, int(merge["actor_summary_interval"]),
                base_doc, event["eventId"], now_iso, counts, warnings,
            )
        except (ExtractionDeadlineError, ModelOutputTruncatedError) as exc:
            warnings.append(f"optional actor summary skipped: {exc}")

        deps.opensearch.request("POST", f"/{MEMORY_INDEX}/_refresh")
        # the records are in the index: a failed COMPLETED write leaves a stale IN_PROGRESS
        # row (logged), never a redelivery that would re-run the model for bookkeeping
        _job_soft(
            deps, job_id, status="COMPLETED", counts=counts, warnings=warnings,
            failure_reason=None,
        )
        return {"job_id": job_id, "status": "COMPLETED", "counts": counts}
    except (RetryableError, DroppedMessage):
        raise
    except (ExtractionDeadlineError, ModelOutputTruncatedError) as exc:
        code = (
            "extraction_deadline" if isinstance(exc, ExtractionDeadlineError)
            else "model_output_truncated"
        )
        _job_soft(
            deps, job_id, status="FAILED", failure_reason=str(exc),
            failure_code=code, warnings=warnings,
        )
        # Core preparation has not applied any ops. Preserve SQS retry/DLQ semantics;
        # a budget exhaustion is not an acknowledgment that silently discards the event.
        raise RetryableError(str(exc)) from exc
    except InputTooLongError as exc:
        # PERMANENT — the prompt was already shrunk once; a redelivery would send
        # the same bytes again (4 receives → DLQ, extraction silently lost)
        reason = f"input_too_long: {exc}"
        _job_soft(deps, job_id, status="FAILED", failure_reason=reason,
                  failure_code="input_too_long", warnings=warnings)
        raise DroppedMessage(reason) from exc
    except ModelResolutionError as exc:
        _job_soft(deps, job_id, status="FAILED", failure_reason=str(exc),
                  failure_code="model_resolution", warnings=warnings)
        raise DroppedMessage(str(exc)) from exc
    except (ClientError, HTTPError) as exc:
        if is_model_validation_error(exc):
            # a 400 the request caused (an invalid model id, a capability the catalog
            # row got wrong, a provider refusing the request) — FAILED with the reason so the hub
            # shows it, then REDELIVERED: the message reaches the DLQ after maxReceiveCount
            # instead of being acknowledged and lost
            detail = _error_reason(exc)
            _job_soft(deps, job_id, status="FAILED", failure_reason=f"model_validation: {detail}",
                      failure_code="model_validation", warnings=warnings)
            raise ModelValidationFailure(detail, model=_chat_model_id(deps)) from exc
        _job_soft(deps, job_id, status="FAILED", failure_reason=f"{type(exc).__name__}: {exc}")
        raise RetryableError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - last-resort job bookkeeping before retry
        _job_soft(deps, job_id, status="FAILED", failure_reason=f"{type(exc).__name__}: {exc}")
        raise RetryableError(str(exc)) from exc


# ----------------------------------------------------------------------------
# Who sent the message
# ----------------------------------------------------------------------------
# The queue takes messages from every agent's execution role, and an agent's process —
# own code, or a shell tool and an injected instruction — writes whatever it likes into
# one. What a message says is therefore held to who SENT it: SQS stamps each message with
# the sender's role id (`SenderId`, `<role id>:<session>`), which no sender chooses, and the
# hub registers that id for the agent the role was made for (`app/services/memory_access.py`,
# one object per role beside the memory prefix, where no agent's role may write). A message
# is acted on only when its sender is registered and everything it names is that agent's:
# the actor, the event's key under that actor and session, and — for the two model blocks —
# an address and a credential provider the registry holds. A message that names what is
# not its sender's (actor, bucket, event key) is dropped with a line in the log, before a
# byte is read or a request sent. Two things are NOT dropped — nothing is read or sent for
# them either, and the message is redelivered, reaching the dead-letter queue if nothing
# changes: a sender that is not registered (yet: an agent deployed before the registration
# existed), and a model block the sender's entry does not hold (an agent that was not
# published again after a provider's address changed — its users' turns).

SENDERS_PREFIX = "memory-senders"


class UnregisteredSender(RetryableError):
    """The role that sent the message has no entry (or the entry could not be read)."""


class UnregisteredProvider(RetryableError):
    """A model block of the message names an address or a credential provider the sender's
    entry does not hold. Nothing is sent — and the message is not dropped: an entry lists
    the providers as they were when it was written, so after a provider's address changed
    the messages of an agent that was not published again name the old one. Those are real
    turns; redelivered, they are acted on if the entry comes to hold their address again
    and otherwise end in the dead-letter queue, where they are kept and counted."""


def sender_role_id(record: dict[str, Any]) -> str:
    sender = str((record.get("attributes") or {}).get("SenderId") or "")
    return sender.split(":", 1)[0]


def _sender_entry(deps: Deps, role_id: str) -> dict[str, Any] | None:
    """The hub's entry for this role, read on every message (the registry's providers in
    it change when an agent is deployed again); None when there is none."""
    if not re.fullmatch(r"[A-Za-z0-9]+", role_id or ""):
        return None
    bucket = os.environ.get("LAUNCHPAD_MEMORY_BUCKET", "")
    try:
        raw = deps.s3.get_object(
            Bucket=bucket, Key=f"{SENDERS_PREFIX}/{role_id}.json")["Body"].read()
    except ClientError as exc:
        if _is_missing_s3(exc):
            return None
        raise UnregisteredSender(
            f"the sender's entry could not be read ({exc.response.get('Error', {}).get('Code')})"
        ) from exc
    try:
        entry = json.loads(raw)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) and entry.get("agent_id") else None


def check_sender(body: dict[str, Any], role_id: str, deps: Deps) -> None:
    """Raise unless the message is its sender's to send (see the block comment above):
    `UnregisteredSender` (redelivered) for a role without an entry, `DroppedMessage` for a
    message that names what is not the sender's, `UnregisteredProvider` (redelivered) for
    a model block the entry does not hold."""
    entry = _sender_entry(deps, role_id)
    if entry is None:
        raise UnregisteredSender(
            f"sender {role_id or '<none>'} is not registered for any agent — the hub "
            "registers an agent's role when it is deployed (scripts/agent-memory.sh narrow)"
        )
    agent_id = str(entry["agent_id"])
    actor_id = str(body.get("actor_id") or "")
    if not actor_id.startswith(f"{agent_id}__"):
        raise DroppedMessage(
            f"sender {role_id} is agent {agent_id}: the message names an actor that is not "
            "that agent's — dropped")
    own_bucket = os.environ.get("LAUNCHPAD_MEMORY_BUCKET", "")
    if body.get("bucket") and body["bucket"] != own_bucket:
        raise DroppedMessage(f"sender {role_id}: the message names another bucket — dropped")
    parts = str(body.get("event_key") or "").split("/")
    under = [str(body.get("store_id") or ""), actor_id,
             f"session_{body.get('session_id') or ''}", "events"]
    if len(parts) != 6 or parts[1:5] != under or not parts[5]:
        raise DroppedMessage(
            f"sender {role_id} is agent {agent_id}: the event key is not under the "
            "message's own store, actor and session — dropped")
    registered = {
        (str(p.get("credential_provider") or ""), str(p.get("base_url") or "").rstrip("/"))
        for p in entry.get("providers") or [] if isinstance(p, dict)
    }
    for name in ("extract_model", "embedding"):
        block = body.get(name)
        if not isinstance(block, dict) or not block.get("model_id"):
            continue  # no block: the message names no model and fails as before
        named = (str(block.get("credential_provider") or ""),
                 str(block.get("base_url") or "").rstrip("/"))
        if named not in registered:
            raise UnregisteredProvider(
                f"sender {role_id} is agent {agent_id}: the {name} block names an address "
                "or a credential provider the registry does not hold — nothing was sent; "
                "the message is redelivered and kept in the dead-letter queue (publish the "
                "agent again after a provider's address changed)")


# ----------------------------------------------------------------------------
# Entry points
# ----------------------------------------------------------------------------


def process_message(body: dict[str, Any], deps: Deps) -> dict[str, Any]:
    kind = body.get("kind")
    if kind == "memory_extract":
        return process_memory_extract(body, deps)
    raise ValueError(f"unknown message kind {kind!r}")  # poison -> dropped, not retried


def _log_outcome(level: int, record: dict[str, Any], body: dict[str, Any] | None,
                 outcome: str, started: float, detail: str = "") -> None:
    logger.log(
        level,
        "message=%s kind=%s job=%s outcome=%s duration_ms=%d%s",
        record.get("messageId"),
        (body or {}).get("kind"),
        message_job_id(body or {}),
        outcome,
        int((time.monotonic() - started) * 1000),
        f" detail={detail}" if detail else "",
    )


def _handle_event(event: dict[str, Any], context: Any) -> dict[str, Any]:
    deps = default_deps()
    failures: list[dict[str, str]] = []
    for record in event.get("Records", []):
        started = time.monotonic()
        try:
            body = json.loads(record["body"])
            if not isinstance(body, dict):
                raise ValueError("message body is not a JSON object")
        except ValueError as exc:
            _log_outcome(logging.ERROR, record, None, "poison", started, f"unparseable: {exc}")
            continue
        _diagnostic_logger.info(
            "message_start message=%s kind=%s job=%s request_id=%s",
            record.get("messageId"), body.get("kind"), message_job_id(body),
            getattr(context, "aws_request_id", None),
        )
        try:
            if body.get("kind") == "memory_extract":  # any other kind is poison below
                check_sender(body, sender_role_id(record), deps)
            result = process_message(body, deps)
        except DroppedMessage as exc:
            # ack-and-drop: the agent is gone
            _log_outcome(logging.WARNING, record, body, "dropped", started, str(exc))
        except ModelValidationFailure as exc:
            # FAILED for the hub, redelivered towards the DLQ — one structured
            # WARNING line per receive names the model and the provider's text
            failures.append({"itemIdentifier": record["messageId"]})
            _log_outcome(logging.WARNING, record, body, "failed_permanent", started,
                         f"reason=model_validation model={exc.model} error={exc}")
        except RetryableError as exc:
            failures.append({"itemIdentifier": record["messageId"]})
            _log_outcome(logging.WARNING, record, body, "retry", started, str(exc))
        except Exception as exc:  # noqa: BLE001 - poison, unless the transport family
            if _is_transient(exc):
                # belt for the processors' own classification: an overload / transport
                # failure that escaped raw is still a redelivery, never an acked drop
                failures.append({"itemIdentifier": record["messageId"]})
                _log_outcome(logging.WARNING, record, body, "retry", started,
                             f"transient {type(exc).__name__}")
                continue
            _log_outcome(logging.ERROR, record, body, "poison", started,
                         f"{type(exc).__name__}: {exc}")
            logger.debug("poison message traceback:\n%s", traceback.format_exc(limit=3))
        else:
            status = (result or {}).get("status", "")
            _log_outcome(logging.INFO, record, body, "ok", started,
                         f"status={status}" if status else "")
    return {"batchItemFailures": failures}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    token = _remaining_seconds.set((lambda: remaining() / 1000) if callable(remaining) else None)
    try:
        return _handle_event(event, context)
    finally:
        _remaining_seconds.reset(token)
