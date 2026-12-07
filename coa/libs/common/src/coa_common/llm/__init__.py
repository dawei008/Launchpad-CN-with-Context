# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The model clients: every model call goes to the model gateway, an OpenAI-compatible endpoint.

This package holds the gateway's settings, its HTTP client and the chat and
embedding clients built on it. Submodules that need an optional library
(``llama_index_llm``) are imported by their users, never from here.

The HTTP client's names (``OpenAICompatClient``, ``ChatResult``, …) are loaded on
first access, not at import: the settings helpers are imported by code that runs
in every Lambda bundle, and those bundles must not need the HTTP client's
``requests`` dependency just to read a setting.
"""

from typing import TYPE_CHECKING, Any

from coa_common.llm.errors import (
    LLMConfigurationError,
    LLMEmptyResponseError,
    LLMError,
    LLMIdleTimeoutError,
    LLMIncompleteStreamError,
    LLMProviderError,
)
from coa_common.llm.settings import OpenAICompatSettings, validate_provider_configuration

__all__ = [
    "FINISH_CONTENT_FILTER",
    "FINISH_LENGTH",
    "FINISH_STOP",
    "ChatResult",
    "EmbeddingsResult",
    "LLMConfigurationError",
    "LLMEmptyResponseError",
    "LLMError",
    "LLMIdleTimeoutError",
    "LLMIncompleteStreamError",
    "LLMProviderError",
    "OpenAICompatClient",
    "OpenAICompatSettings",
    "default_client",
    "validate_provider_configuration",
]

if TYPE_CHECKING:
    from coa_common.llm.openai_client import (
        FINISH_CONTENT_FILTER,
        FINISH_LENGTH,
        FINISH_STOP,
        ChatResult,
        EmbeddingsResult,
        OpenAICompatClient,
        default_client,
    )

_CLIENT_NAMES = frozenset(
    {
        "FINISH_CONTENT_FILTER",
        "FINISH_LENGTH",
        "FINISH_STOP",
        "ChatResult",
        "EmbeddingsResult",
        "OpenAICompatClient",
        "default_client",
    }
)


def __getattr__(name: str) -> Any:
    """Load the HTTP client module the first time one of its names is asked for (PEP 562)."""
    if name in _CLIENT_NAMES:
        import importlib

        return getattr(importlib.import_module("coa_common.llm.openai_client"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
