# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The JSON-returning chat client, on the model gateway (an OpenAI-compatible endpoint).

Used by database-scan enrichment (table and column descriptions, relationship
inference) and SHACL constraint inference. ``invoke()`` returns a
``BedrockInvocationResult`` and raises ``BedrockTruncationError`` /
``InputTooLargeError`` / ``ValueError`` (the shared types in ``coa_common.bedrock``).
"""

from __future__ import annotations

import json
import logging
import time

from coa_common.bedrock import (
    _DEFAULT_MAX_INPUT_CHARS,
    _DEFAULT_READ_TIMEOUT,
    BedrockInvocationResult,
    BedrockTruncationError,
    InputTooLargeError,
    resolve_chat_model_id,
)
from coa_common.config import resolve_region
from coa_common.llm.errors import LLMConfigurationError, LLMEmptyResponseError
from coa_common.llm.openai_client import FINISH_CONTENT_FILTER, FINISH_LENGTH, OpenAICompatClient, default_client

logger = logging.getLogger(__name__)


class OpenAICompatChatClient:
    """Calls a chat model on the gateway and parses its JSON answer.

    Args:
        region: Unused for the model call: the model gateway has no region.
        model_id: Model name on the gateway. Defaults to ``BEDROCK_CHAT_MODEL_ID``.
        read_timeout: Wall-clock budget of one ``invoke`` in seconds. The call is
            streamed, so this is not limited by the gateway's read timeout.
        max_input_chars: Maximum combined prompt length; larger raises ``InputTooLargeError``.
        client: The HTTP client; defaults to the process-wide one.
    """

    def __init__(
        self,
        region: str | None = None,
        model_id: str | None = None,
        read_timeout: int = _DEFAULT_READ_TIMEOUT,
        max_input_chars: int = _DEFAULT_MAX_INPUT_CHARS,
        *,
        client: OpenAICompatClient | None = None,
    ) -> None:
        """Resolve the model name; no network call is made here (see class Args)."""
        self._region = region or resolve_region()
        resolved = model_id or resolve_chat_model_id()
        if not resolved:
            raise LLMConfigurationError("no chat model configured: set BEDROCK_CHAT_MODEL_ID to the endpoint's model")
        self._model_id = resolved
        self._max_input_chars = max_input_chars
        self._read_timeout = read_timeout
        self._openai = client

    def invoke(self, system_prompt: str, user_prompt: str, max_tokens: int = 4096) -> BedrockInvocationResult:
        """Call the model, parse its JSON answer, and return it with token usage and latency."""
        input_chars = len(system_prompt) + len(user_prompt)
        if input_chars > self._max_input_chars:
            logger.warning("LLM input too large: %d chars (limit %d)", input_chars, self._max_input_chars)
            raise InputTooLargeError(
                f"Combined prompt is {input_chars} chars, exceeds limit of {self._max_input_chars}"
            )

        client = self._openai or default_client()
        start = time.monotonic()
        try:
            result = client.chat(
                model=self._model_id,
                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                max_tokens=max_tokens,
                deadline_s=float(self._read_timeout),
            )
        except LLMEmptyResponseError as exc:
            if exc.finish_reason == FINISH_LENGTH:
                # The whole budget went to reasoning: the caller's truncation
                # handling (retry with a smaller batch) is the right response.
                raise BedrockTruncationError(
                    model_id=self._model_id, output_tokens=exc.output_tokens, max_tokens=max_tokens
                ) from exc
            raise
        latency_ms = (time.monotonic() - start) * 1000
        logger.info(
            "LLM response: model=%s finish_reason=%s input_tokens=%d output_tokens=%d",
            self._model_id,
            result.finish_reason,
            result.input_tokens,
            result.output_tokens,
        )
        if result.truncated:
            raise BedrockTruncationError(
                model_id=self._model_id, output_tokens=result.output_tokens, max_tokens=max_tokens
            )
        if result.finish_reason == FINISH_CONTENT_FILTER and not result.text.strip():
            raise ValueError("model filtered its own output (finish_reason=content_filter)")

        text = result.text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as e:
            logger.error("Failed to parse LLM response: %s", e)
            raise ValueError(f"Invalid LLM response format: {e}") from e
        return BedrockInvocationResult(
            result=parsed,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            latency_ms=latency_ms,
        )
