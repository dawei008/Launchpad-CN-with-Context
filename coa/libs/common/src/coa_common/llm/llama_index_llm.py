# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A LlamaIndex LLM backed by the OpenAI-compatible provider.

graphrag-toolkit takes any LlamaIndex ``LLM`` instance for document extraction
(``GraphRAGConfig.extraction_llm``) and for retrieval-time keyword extraction
(``GraphRAGConfig.response_llm``). This class is that instance: the model it
calls is on the model gateway.

It goes through :class:`coa_common.llm.OpenAICompatClient` instead of a
LlamaIndex OpenAI integration for three reasons: every call is streamed and
accumulated (extraction calls are budgeted at 300 s, past the gateway's read
timeout), reasoning text never reaches the answer, and no further package is
needed in the kg-build image.

This module imports ``llama_index`` at import time, so import it only where
LlamaIndex is installed (kg-build and serve's lexical path). Instances hold
plain fields and no client, so they survive the pickling graphrag uses to hand
the extraction LLM to spawn-started worker processes.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from llama_index.core.base.llms.types import (
    ChatMessage,
    ChatResponse,
    CompletionResponse,
    CompletionResponseGen,
    LLMMetadata,
    MessageRole,
)
from llama_index.core.llms.callbacks import llm_chat_callback, llm_completion_callback
from llama_index.core.llms.custom import CustomLLM

from coa_common.llm.openai_client import FINISH_LENGTH, ChatResult, default_client

# Wraps every provider call made by any instance in this process: receives the
# model name and a zero-argument function that performs the call. Serve installs
# one to account the call's tokens to the request in flight. Process-wide and not
# part of an instance, so it is never pickled.
CallWrapper = Callable[[str, Callable[[], ChatResult]], ChatResult]
_call_wrapper: CallWrapper | None = None

_ROLES = {MessageRole.SYSTEM: "system", MessageRole.USER: "user", MessageRole.ASSISTANT: "assistant"}


def set_call_wrapper(wrapper: CallWrapper | None) -> None:
    """Install (or clear) the process-wide wrapper around provider calls."""
    global _call_wrapper
    _call_wrapper = wrapper


def _raw(result: ChatResult) -> dict[str, Any]:
    """Usage and stop reason in the Converse shape that readers of ``raw`` already understand."""
    return {
        "usage": result.converse_usage(),
        "stopReason": "max_tokens" if result.finish_reason == FINISH_LENGTH else result.finish_reason,
    }


class OpenAICompatLlamaLLM(CustomLLM):
    """LlamaIndex chat LLM for an OpenAI-compatible endpoint.

    Attributes:
        model: Model name on the endpoint.
        max_tokens: Output budget for the answer (reasoning headroom is added per request).
        timeout: Wall-clock budget of one call in seconds, retries included.
        temperature: Sent only when set.
        context_window: Reported to LlamaIndex for prompt sizing.
    """

    model: str
    max_tokens: int = 4096
    timeout: float = 120.0
    temperature: float | None = None
    context_window: int = 128_000

    @classmethod
    def class_name(cls) -> str:
        """LlamaIndex serialization name."""
        return "OpenAICompatLlamaLLM"

    @property
    def metadata(self) -> LLMMetadata:
        """Model metadata; a chat model, so ``predict`` keeps system and user roles apart."""
        return LLMMetadata(
            context_window=self.context_window,
            num_output=self.max_tokens,
            is_chat_model=True,
            model_name=self.model,
        )

    def _run(self, messages: list[dict[str, str]]) -> ChatResult:
        def call() -> ChatResult:
            return default_client().chat(
                model=self.model,
                messages=messages,
                max_tokens=self.max_tokens,
                temperature=self.temperature,
                deadline_s=self.timeout,
            )

        wrapper = _call_wrapper
        return wrapper(self.model, call) if wrapper is not None else call()

    @llm_chat_callback()
    def chat(self, messages: Sequence[ChatMessage], **kwargs: Any) -> ChatResponse:
        """Send the conversation; return the answer text with usage in ``raw``."""
        payload = [{"role": _ROLES.get(m.role, "user"), "content": m.content or ""} for m in messages]
        result = self._run(payload)
        return ChatResponse(message=ChatMessage(role=MessageRole.ASSISTANT, content=result.text), raw=_raw(result))

    @llm_completion_callback()
    def complete(self, prompt: str, formatted: bool = False, **kwargs: Any) -> CompletionResponse:
        """Send ``prompt`` as one user message."""
        result = self._run([{"role": "user", "content": prompt}])
        return CompletionResponse(text=result.text, raw=_raw(result))

    @llm_completion_callback()
    def stream_complete(self, prompt: str, formatted: bool = False, **kwargs: Any) -> CompletionResponseGen:
        """Yield the whole answer as one item (it is accumulated from the provider's stream)."""
        result = self._run([{"role": "user", "content": prompt}])

        def gen() -> CompletionResponseGen:
            yield CompletionResponse(text=result.text, delta=result.text, raw=_raw(result))

        return gen()


def make_llama_index_llm(
    model: str,
    *,
    max_tokens: int = 4096,
    timeout: float = 120.0,
    temperature: float | None = None,
) -> OpenAICompatLlamaLLM:
    """A picklable LlamaIndex LLM for ``model`` on the configured OpenAI-compatible endpoint."""
    return OpenAICompatLlamaLLM(model=model, max_tokens=max_tokens, timeout=timeout, temperature=temperature)
