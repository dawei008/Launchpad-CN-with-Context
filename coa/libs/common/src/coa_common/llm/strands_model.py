# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A Strands model for the OpenAI-compatible provider.

Strands ships ``strands.models.openai.OpenAIModel``; this module only configures
it for the endpoint in the environment. ``strands`` and ``openai`` are imported
inside the function: only the services that run Strands agents (serve, workflow
agents) install them.
"""

from __future__ import annotations

from typing import Any

from coa_common.llm.errors import LLMConfigurationError
from coa_common.llm.secrets import get_api_key
from coa_common.llm.settings import OpenAICompatSettings


def build_strands_openai_model(
    model_id: str,
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
    settings: OpenAICompatSettings | None = None,
    api_key: str | None = None,
) -> Any:
    """Build a Strands ``OpenAIModel`` for the configured OpenAI-compatible endpoint.

    Strands streams every model turn (with ``include_usage``), so a long turn is
    not cut by the gateway's read timeout, and it keeps reasoning deltas apart
    from the answer and from tool calls.

    Args:
        model_id: Model name on the endpoint. Required: unlike ``BedrockModel``
            there is no provider default to fall back to.
        max_tokens: Output budget of one turn. The configured reasoning headroom
            is added, because a reasoning model spends output tokens before it
            answers or calls a tool. None sends no limit.
        temperature: Sent only when given.
        settings: Endpoint settings; read from the environment when omitted.
        api_key: The bearer key; read from Secrets Manager (cached) when omitted.
            It is handed to the OpenAI client in memory only.

    Raises:
        LLMConfigurationError: ``model_id`` is empty.
    """
    if not model_id:
        raise LLMConfigurationError(
            "a model name is required for the OpenAI-compatible provider; there is no default model"
        )
    import httpx
    from strands.models.openai import OpenAIModel

    settings = settings or OpenAICompatSettings.from_env()
    key = api_key if api_key is not None else get_api_key(settings.api_key_secret_id, settings.secret_region)
    params: dict[str, Any] = {}
    if max_tokens is not None:
        params["max_tokens"] = settings.output_budget(max_tokens)
    if temperature is not None:
        params["temperature"] = temperature
    if settings.reasoning_effort:
        params["reasoning_effort"] = settings.reasoning_effort
    return OpenAIModel(
        client_args={
            "base_url": settings.base_url,
            "api_key": key,
            # Read timeout = the longest silence between two bytes of the stream.
            "timeout": httpx.Timeout(settings.stream_idle_timeout_s, connect=settings.connect_timeout_s),
            # One SDK retry, not the client's usual budget: Strands retries a throttled
            # turn itself, and a turn that timed out in silence should not be repeated
            # more than once (it bills the reasoning tokens again).
            "max_retries": min(1, settings.max_retries),
        },
        model_id=model_id,
        params=params,
    )
