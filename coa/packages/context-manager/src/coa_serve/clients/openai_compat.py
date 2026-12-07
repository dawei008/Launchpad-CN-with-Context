# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The serve ``LLMClient``: the model gateway, an OpenAI-compatible endpoint.

The only implementation of the protocol. NL-to-SQL, NL-to-SPARQL, synthesis and
the deep-reasoning planner read its ``ConverseResult`` values.

Every call is streamed from the endpoint and accumulated (see
``coa_common.llm.openai_client``), including :meth:`converse`.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import structlog
from coa_common import resolve_region
from coa_common.embeddings import resolve_embed_dimensions
from coa_common.llm import (
    FINISH_CONTENT_FILTER,
    FINISH_LENGTH,
    FINISH_STOP,
    ChatResult,
    LLMConfigurationError,
    OpenAICompatClient,
    default_client,
    validate_provider_configuration,
)
from coa_common.llm.embeddings import OpenAICompatEmbedder

from ..llm_usage import REASON_PROVIDER_ERROR, REASON_STREAM_ABANDONED, current_tracker, record_usage
from ..schema_visibility import note_prompt_schema
from .base import (
    STOP_REASON_MAX_TOKENS,
    ContentFilteredError,
    ConverseResult,
    instrumented,
)

logger = structlog.get_logger(__name__)

_EXECUTOR = ThreadPoolExecutor(max_workers=10, thread_name_prefix="openai-compat")

# Timeout for queue.get() so a dead worker cannot hang the consumer forever.
_STREAM_QUEUE_TIMEOUT_S = 300

# finish_reason -> the Converse stopReason vocabulary the rest of serve reads.
_STOP_REASONS = {
    FINISH_STOP: "end_turn",
    FINISH_LENGTH: STOP_REASON_MAX_TOKENS,
    FINISH_CONTENT_FILTER: "content_filtered",
    "tool_calls": "tool_use",
}


def _stop_reason(finish_reason: str) -> str:
    return _STOP_REASONS.get(finish_reason, finish_reason)


def _log_detached_worker_result(task: Any) -> None:
    """Surface a detached stream worker's failure instead of discarding it."""
    try:
        task.result()
    except asyncio.CancelledError:  # pragma: no cover - normal on shutdown
        pass
    except Exception as exc:  # noqa: BLE001 - diagnostics only
        logger.debug("openai_compat_stream_worker_after_detach", error=type(exc).__name__)


class OpenAICompatLLMClient:
    """Chat and query embeddings through an OpenAI-compatible endpoint."""

    def __init__(
        self,
        model_id: str | None = None,
        embed_model_id: str | None = None,
        region: str | None = None,
        embed_dimensions: int | None = None,
        *,
        client: OpenAICompatClient | None = None,
    ):
        """Configure the client's models; no network call is made here.

        Args:
            model_id: Chat model name on the endpoint. Defaults to ``BEDROCK_MODEL_ID``
                (the variable the stack sets for the query model).
            embed_model_id: Embedding model name. Defaults to ``BEDROCK_EMBED_MODEL_ID``.
            region: Deployment region; used only as the Secrets Manager region default.
            embed_dimensions: Query-vector length. Defaults to ``BEDROCK_EMBED_DIMENSIONS``, then 1024.
            client: The HTTP client; defaults to the process-wide one.
        """
        # Refuses a missing endpoint or secret.
        validate_provider_configuration()
        resolved = model_id or os.environ.get("BEDROCK_MODEL_ID", "")
        if not resolved:
            raise LLMConfigurationError("no query model configured: set BEDROCK_MODEL_ID to the endpoint's model")
        self._model_id = resolved
        self._region = region or os.environ.get("BEDROCK_REGION", resolve_region())
        self._openai = client
        self._embedder = OpenAICompatEmbedder(
            model_id=embed_model_id,
            dimensions=embed_dimensions if embed_dimensions is not None else resolve_embed_dimensions(),
            region=self._region,
            client=client,
        )
        self._embed_model_id = self._embedder.model_id
        # Same variable as the Bedrock client's read timeout; here it is the
        # wall-clock budget of one converse() call.
        self._deadline_s = float(os.environ.get("BEDROCK_READ_TIMEOUT", "120"))
        logger.info(
            "openai_compat_client_configured",
            model_id=self._model_id,
            embed_model_id=self._embed_model_id,
            embed_dimensions=self._embedder.dimensions,
        )

    @property
    def model_id(self) -> str:
        """Return the default chat model name for this client."""
        return self._model_id

    def prime(self) -> None:
        """Nothing to load: this provider has no per-model temperature table."""

    def _client(self) -> OpenAICompatClient:
        return self._openai or default_client()

    async def close(self) -> None:
        """Close an injected HTTP client; the process-wide one is shared and stays open."""
        if self._openai is not None:
            self._openai.close()

    def _effective_model_id(self, model_id: str | None) -> str:
        """The per-call override when given, else the client's model."""
        if model_id and model_id != self._model_id:
            logger.info("using_model_override", override=model_id, default=self._model_id)
        return model_id or self._model_id

    @staticmethod
    def _messages(prompt: str, system: str | None, guard_content: str | None) -> list[dict[str, str]]:
        """The system message (when given) and the single user message.

        ``guard_content`` is appended to the prompt as ordinary text: callers use
        it as their only channel for the user's text, so it must reach the model.
        """
        # Every prompt the model sees passes here; for a caller without viewSource
        # the schema names in it are recorded so the response scrub can redact them
        # where the model could have copied them into a constant (no-op otherwise).
        note_prompt_schema(prompt, system, guard_content)
        user = "\n\n".join(part for part in (prompt, guard_content) if part)
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})
        return messages

    @instrumented("openai_compat")
    async def converse(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int = 4096,
        temperature: float | None = None,
        guard_content: str | None = None,
        model_id: str | None = None,
        effort: str | None = None,
    ) -> ConverseResult:
        """Send a single-turn prompt and return the accumulated answer.

        Args:
            prompt: The main prompt text.
            system: Optional system instruction text.
            max_tokens: Output budget for the answer; reasoning headroom is added to the request.
            temperature: Sent when given; dropped for a model that rejects it.
            guard_content: User text appended to the prompt.
            model_id: Per-call model override.
            effort: Sent as ``reasoning_effort`` when given; dropped for a model that rejects it.

        Returns:
            A ConverseResult. ``stop_reason`` is ``max_tokens`` when the answer was cut off.

        Raises:
            ContentFilteredError: The model filtered its own output and returned no text.
            LLMEmptyResponseError: No visible answer (a ``ValueError``).
            LLMProviderError: The endpoint failed after retries.
        """
        model = self._effective_model_id(model_id)
        messages = self._messages(prompt, system, guard_content)
        client = self._client()
        tracker = current_tracker()
        handle = tracker.register_call("converse", model) if tracker is not None else None

        def _call() -> ChatResult:
            try:
                result = client.chat(
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    reasoning_effort=effort,
                    deadline_s=self._deadline_s,
                )
            except BaseException:
                if handle is not None:
                    tracker.fail_call(handle, REASON_PROVIDER_ERROR)
                raise
            if handle is not None:
                record_usage(tracker, handle, result.converse_usage())
            return result

        result = await asyncio.get_running_loop().run_in_executor(_EXECUTOR, _call)
        stop_reason = _stop_reason(result.finish_reason)
        if not result.text.strip() and result.finish_reason == FINISH_CONTENT_FILTER:
            raise ContentFilteredError(
                f"Model filtered its own output: stopReason={stop_reason}", stop_reason=stop_reason
            )
        if stop_reason == STOP_REASON_MAX_TOKENS:
            logger.warning("bedrock_output_truncated", model=model, max_tokens=max_tokens, text_chars=len(result.text))
        return ConverseResult(text=result.text, stop_reason=stop_reason)

    async def converse_stream(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int = 4096,
        guard_content: str | None = None,
        model_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Stream the answer's text fragments as they arrive.

        A worker thread reads the HTTP stream and hands fragments to the event
        loop through a queue. When the consumer stops early the worker is told
        to stop reading, and the call's usage is reported incomplete.
        """
        model = self._effective_model_id(model_id)
        messages = self._messages(prompt, system, guard_content)
        client = self._client()

        queue: asyncio.Queue[str | Exception | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        abandoned = threading.Event()
        tracker = current_tracker()
        handle = tracker.register_call("converse_stream", model) if tracker is not None else None

        def _run_stream() -> None:
            try:
                for item in client.chat_stream(
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    deadline_s=float(_STREAM_QUEUE_TIMEOUT_S),
                    cancel=abandoned,
                ):
                    if isinstance(item, ChatResult):
                        if handle is not None:
                            record_usage(tracker, handle, item.converse_usage())
                        if item.truncated:
                            logger.warning(
                                "bedrock_output_truncated", model=model, max_tokens=max_tokens, streaming=True
                            )
                    else:
                        loop.call_soon_threadsafe(queue.put_nowait, item)
                loop.call_soon_threadsafe(queue.put_nowait, None)
            except Exception as e:  # noqa: BLE001 - handed to the consumer
                if handle is not None:
                    tracker.fail_call(handle, REASON_STREAM_ABANDONED if abandoned.is_set() else REASON_PROVIDER_ERROR)
                loop.call_soon_threadsafe(queue.put_nowait, e)

        task = loop.run_in_executor(_EXECUTOR, _run_stream)
        pending_exception: Exception | None = None
        try:
            while True:
                item = await asyncio.wait_for(queue.get(), timeout=_STREAM_QUEUE_TIMEOUT_S)
                if item is None:
                    break
                if isinstance(item, Exception):
                    pending_exception = item
                    break
                yield item
        except TimeoutError:
            pending_exception = TimeoutError("model stream timed out waiting for the next token")
        finally:
            # Never await the worker here: it reads the response in a thread with no
            # cancellation point, and on early generator close (GeneratorExit thrown at
            # the `yield`) awaiting in this `finally` makes CPython raise "async
            # generator ignored GeneratorExit". Signal it, detach it, and surface a
            # late failure through the callback.
            abandoned.set()
            task.add_done_callback(_log_detached_worker_result)

        if pending_exception:
            raise pending_exception

    @instrumented("openai_compat")
    async def embed(self, text: str) -> list[float]:
        """Embed query text with the shared embedder (same model and dimension as ingestion)."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_EXECUTOR, self._embedder.embed_query, text)

    async def health_check(self) -> dict[str, Any]:
        """Probe the endpoint with a test embedding. Never raises."""
        try:
            await self.embed("health")
            return {"status": "ok", "model": self._model_id}
        except Exception:
            return {"status": "error", "detail": "Health check failed"}
