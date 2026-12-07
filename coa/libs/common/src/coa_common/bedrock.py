# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Shared types of the chat client (``coa_common.llm.chat``): the result and the errors."""

from __future__ import annotations

import os
from dataclasses import dataclass


def resolve_chat_model_id() -> str:
    """The chat/completion model name a caller gets when it passes none (table enrichment, constraint inference).

    Reads ``BEDROCK_CHAT_MODEL_ID`` (not ``BEDROCK_MODEL_ID``, which other
    services use for other models). There is no built-in name: ``""`` when the
    variable is unset or empty, which the chat client refuses.
    """
    return os.environ.get("BEDROCK_CHAT_MODEL_ID") or ""


_DEFAULT_READ_TIMEOUT = 90

_DEFAULT_MAX_INPUT_CHARS = 200_000


class BedrockTruncationError(ValueError):
    """Raised when the model exhausts the requested output-token budget."""

    def __init__(self, *, model_id: str, output_tokens: int, max_tokens: int) -> None:
        """Capture the safe diagnostics needed to identify budget exhaustion."""
        self.model_id = model_id
        self.stop_reason = "max_tokens"
        self.output_tokens = output_tokens
        self.max_tokens = max_tokens
        super().__init__(
            "Model response truncated: "
            f"model={model_id} stop_reason={self.stop_reason} "
            f"output_tokens={output_tokens} requested_max_tokens={max_tokens}"
        )


class InputTooLargeError(ValueError):
    """Raised when the combined prompt exceeds the configured input-size cap."""


@dataclass(frozen=True)
class BedrockInvocationResult:
    """Result of a chat client call: the parsed content and the token usage."""

    result: dict | list
    input_tokens: int
    output_tokens: int
    latency_ms: float
