# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Stand-ins for the model call (``complete_text``) of a module under test, with no network."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

from coa_common.llm.openai_client import ChatResult

GROUNDING = "coa_ontology.inducer.services.grounding.complete_text"


def chat_result(text: str, *, finish_reason: str = "stop", input_tokens: int = 0, output_tokens: int = 0) -> ChatResult:
    """A completed model call with ``text`` as its answer."""
    return ChatResult(
        text=text,
        finish_reason=finish_reason,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=0,
        usage_reported=True,
        model="",
        max_tokens=0,
        latency_ms=0.0,
    )


def model_answering(reply: str | ChatResult | BaseException | Callable[..., Any], *, target: str = GROUNDING) -> Any:
    """Patch ``target`` (a module's ``complete_text``) for a ``with`` block; the block gets the mock.

    ``reply`` is the answer text, a ``ChatResult``, an exception to raise, or a callable that
    takes the call's keyword arguments (``model``, ``prompt``, ``system``, ``max_tokens``,
    ``deadline_s``) and returns one of those.
    """

    def call(**kwargs: Any) -> ChatResult:
        value = reply(**kwargs) if callable(reply) else reply
        if isinstance(value, BaseException):
            raise value
        return value if isinstance(value, ChatResult) else chat_result(value)

    return patch(target, MagicMock(side_effect=call))
