# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The model gateway's settings: what is required, and what is refused."""

from __future__ import annotations

import pytest
from coa_common.llm import (
    LLMConfigurationError,
    OpenAICompatSettings,
    validate_provider_configuration,
)

_VARS = (
    "COA_LLM_BASE_URL",
    "COA_LLM_API_KEY_SECRET_ARN",
    "COA_LLM_SECRET_REGION",
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _VARS:
        monkeypatch.delenv(name, raising=False)


def test_an_unconfigured_gateway_is_refused_and_the_message_says_where_to_set_it(monkeypatch):
    # No address and no key: there is no other provider to fall back to.
    for check in (validate_provider_configuration, OpenAICompatSettings.from_env):
        with pytest.raises(LLMConfigurationError, match="model gateway is not configured.*llm_base_url") as refused:
            check()
        assert "SCL_LLM_BASE_URL" in str(refused.value) and "llm_api_key_secret_arn" in str(refused.value)


def test_a_provider_variable_left_in_the_environment_is_not_read(monkeypatch):
    # No variable chooses a provider: any value of COA_LLM_PROVIDER leaves the gateway in use.
    monkeypatch.setenv("COA_LLM_PROVIDER", "bedrock")
    monkeypatch.setenv("COA_LLM_BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("COA_LLM_API_KEY_SECRET_ARN", "coa/llm-key")
    validate_provider_configuration()


def test_settings_require_url_and_secret(monkeypatch):
    with pytest.raises(LLMConfigurationError, match="COA_LLM_BASE_URL"):
        OpenAICompatSettings.from_env()
    monkeypatch.setenv("COA_LLM_BASE_URL", "https://gateway.example/v1/")
    with pytest.raises(LLMConfigurationError, match="COA_LLM_API_KEY_SECRET_ARN"):
        OpenAICompatSettings.from_env()
    monkeypatch.setenv("COA_LLM_API_KEY_SECRET_ARN", "coa/llm-key")
    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    settings = OpenAICompatSettings.from_env()
    assert settings.base_url == "https://gateway.example/v1"
    assert settings.api_key_secret_id == "coa/llm-key"
    assert settings.secret_region == "cn-northwest-1"
    assert settings.stream_idle_timeout_s < 120  # below the gateway's origin read timeout
    assert settings.embed_batch_size == 16
    assert settings.embed_max_input_chars == 8000


def test_settings_reject_a_bad_number(monkeypatch):
    monkeypatch.setenv("COA_LLM_BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("COA_LLM_API_KEY_SECRET_ARN", "coa/llm-key")
    monkeypatch.setenv("COA_LLM_EMBED_BATCH_SIZE", "0")
    with pytest.raises(LLMConfigurationError, match="COA_LLM_EMBED_BATCH_SIZE"):
        OpenAICompatSettings.from_env()


def test_output_budget_adds_headroom_and_doubles_on_retry():
    settings = OpenAICompatSettings(base_url="http://x/v1", api_key_secret_id="s", secret_region="r")
    assert settings.output_budget(64) == 64 + 4096
    assert settings.output_budget(64, attempt=1) == 2 * (64 + 4096)
    capped = OpenAICompatSettings(
        base_url="http://x/v1", api_key_secret_id="s", secret_region="r", max_output_tokens=5000
    )
    assert capped.output_budget(16384) == 5000
