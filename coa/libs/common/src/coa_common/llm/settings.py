# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The settings of the model gateway (an OpenAI-compatible endpoint), the only model provider.

Everything is read from the environment when asked for, not at import time, so a
process (and a test) sees the value in force at the moment of the call. Nothing
here has a default for the gateway's address or its key: a process that calls a
model without them is refused with a message that names what to set.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from coa_common.config import resolve_region
from coa_common.llm.errors import LLMConfigurationError

BASE_URL_ENV = "COA_LLM_BASE_URL"
API_KEY_SECRET_ENV = "COA_LLM_API_KEY_SECRET_ARN"  # nosec B105 - a variable name, not a secret
SECRET_REGION_ENV = "COA_LLM_SECRET_REGION"  # nosec B105 - a variable name, not a secret

# Where an operator sets the two required values: the deployment's context keys (or
# the variables read by the deploy script), which the stacks pass on as the two variables above.
_WHERE_TO_CONFIGURE = (
    "the deployment sets it from the model gateway settings: context key llm_base_url "
    "(SCL_LLM_BASE_URL) and llm_api_key_secret_arn (SCL_LLM_API_KEY_SECRET_ARN)"
)


def validate_provider_configuration() -> None:
    """Check the model configuration once, at start-up.

    Requires the gateway's endpoint and its key secret to be configured.

    Raises:
        LLMConfigurationError: the configuration is incomplete.
    """
    OpenAICompatSettings.from_env()


def _float_env(name: str, default: float, *, minimum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise LLMConfigurationError(f"{name} must be a number; got {raw!r}") from exc
    if value < minimum:
        raise LLMConfigurationError(f"{name} must be >= {minimum}; got {raw!r}")
    return value


def _int_env(name: str, default: int, *, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise LLMConfigurationError(f"{name} must be an integer; got {raw!r}") from exc
    if value < minimum:
        raise LLMConfigurationError(f"{name} must be >= {minimum}; got {raw!r}")
    return value


@dataclass(frozen=True)
class OpenAICompatSettings:
    """Connection and tuning settings of the OpenAI-compatible endpoint.

    Attributes:
        base_url: Endpoint root including the version segment, e.g. ``https://host/v1``.
        api_key_secret_id: Secrets Manager secret ARN or name holding the bearer key.
        secret_region: Region of that secret.
        connect_timeout_s: TCP/TLS connect timeout.
        stream_idle_timeout_s: Longest silence tolerated between two bytes of a
            response. Kept below the gateway's own 120 s origin read timeout.
        max_retries: Retries after the first attempt for transient failures.
        max_backoff_s: Cap on one backoff sleep.
        reasoning_headroom_tokens: Added to every caller's output budget, because a
            reasoning model spends output tokens before it writes the answer.
        max_output_tokens: Upper bound on the ``max_tokens`` sent; 0 means no bound.
        empty_retries: Extra attempts, each with a doubled budget, when a response
            carries no visible answer.
        reasoning_effort: ``reasoning_effort`` sent when the caller gives none; empty sends none.
        embed_batch_size: Texts per embeddings request.
        embed_max_input_chars: Per-text character cap before embedding.
        embed_timeout_s: Wall-clock budget of one embeddings request.
    """

    base_url: str
    api_key_secret_id: str
    secret_region: str
    connect_timeout_s: float = 10.0
    stream_idle_timeout_s: float = 110.0
    max_retries: int = 4
    max_backoff_s: float = 20.0
    reasoning_headroom_tokens: int = 4096
    max_output_tokens: int = 0
    empty_retries: int = 1
    reasoning_effort: str = ""
    embed_batch_size: int = 16
    embed_max_input_chars: int = 8000
    embed_timeout_s: float = 100.0

    @classmethod
    def from_env(cls) -> OpenAICompatSettings:
        """Read the settings; raise when the endpoint or the secret is not configured."""
        base_url = os.environ.get(BASE_URL_ENV, "").strip().rstrip("/")
        secret_id = os.environ.get(API_KEY_SECRET_ENV, "").strip()
        if not base_url.startswith(("https://", "http://")):
            raise LLMConfigurationError(
                f"the model gateway is not configured: {BASE_URL_ENV} must be its http(s) endpoint root "
                f"({_WHERE_TO_CONFIGURE})"
            )
        if not secret_id:
            raise LLMConfigurationError(
                f"the model gateway is not configured: {API_KEY_SECRET_ENV} must name the Secrets Manager "
                f"secret that holds its key ({_WHERE_TO_CONFIGURE})"
            )
        return cls(
            base_url=base_url,
            api_key_secret_id=secret_id,
            secret_region=os.environ.get(SECRET_REGION_ENV, "").strip() or resolve_region(),
            connect_timeout_s=_float_env("COA_LLM_CONNECT_TIMEOUT_S", 10.0, minimum=0.1),
            stream_idle_timeout_s=_float_env("COA_LLM_STREAM_IDLE_TIMEOUT_S", 110.0, minimum=1.0),
            max_retries=_int_env("COA_LLM_MAX_RETRIES", 4, minimum=0),
            max_backoff_s=_float_env("COA_LLM_MAX_BACKOFF_S", 20.0, minimum=0.0),
            reasoning_headroom_tokens=_int_env("COA_LLM_REASONING_HEADROOM_TOKENS", 4096, minimum=0),
            max_output_tokens=_int_env("COA_LLM_MAX_OUTPUT_TOKENS", 0, minimum=0),
            empty_retries=_int_env("COA_LLM_EMPTY_RETRIES", 1, minimum=0),
            reasoning_effort=os.environ.get("COA_LLM_REASONING_EFFORT", "").strip(),
            embed_batch_size=_int_env("COA_LLM_EMBED_BATCH_SIZE", 16, minimum=1),
            embed_max_input_chars=_int_env("COA_LLM_EMBED_MAX_INPUT_CHARS", 8000, minimum=1),
            embed_timeout_s=_float_env("COA_LLM_EMBED_TIMEOUT_S", 100.0, minimum=1.0),
        )

    def output_budget(self, requested: int, *, attempt: int = 0) -> int:
        """The ``max_tokens`` to send for a caller budget of ``requested``.

        ``attempt`` counts empty-answer retries; each one doubles the budget.
        """
        budget = (max(1, requested) + self.reasoning_headroom_tokens) * (2**attempt)
        if self.max_output_tokens:
            budget = min(budget, self.max_output_tokens)
        return budget
