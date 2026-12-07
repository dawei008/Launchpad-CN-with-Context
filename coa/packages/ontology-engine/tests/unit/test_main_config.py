# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for main.py's app.state.config defaults.

The URLs used for internal HTTP self-calls (e.g. the validation routine
fetching ontology turtle via /ontologies/) must default to localhost so they resolve.
"""

import importlib

import pytest

pytestmark = pytest.mark.unit


def _reload_main():
    """Re-import coa_ontology.main picking up current env vars.

    The module builds app.state.config at import time, so we must purge any
    cached import to let os.getenv() see the current environment.
    """
    import coa_ontology.main as mod

    return importlib.reload(mod)


@pytest.fixture
def clean_env(monkeypatch):
    """Unset every env var main.py consults so we see pure defaults."""
    for var in (
        "DATA_CATALOG_URL",
        "EMBEDDING_GENERATOR_URL",
        "ONTOLOGY_CATALOG_URL",
        "LLM_MODEL_ID",
        "LLM_REGION",
        "BEDROCK_REGION",
        "BEDROCK_EMBED_MODEL_ID",
        "BEDROCK_CHAT_MODEL_ID",
        "GROUNDING_LLM_MODEL_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    yield monkeypatch


class TestConfigDefaults:
    def test_ontology_catalog_url_defaults_to_localhost_8001(self, clean_env):
        """Regression test — pre-fix default was 'http://ontology-catalog:8000'
        which caused DNS failures in the consolidated deployment. Must stay on
        a localhost default so internal HTTP self-calls resolve.
        """
        mod = _reload_main()
        assert mod.app.state.config["ontology_catalog_url"] == "http://localhost:8001"

    def test_embedding_generator_url_defaults_to_localhost_8001(self, clean_env):
        """Same consolidation-leftover issue — old default was
        'http://embedding-generator:8000'.
        """
        mod = _reload_main()
        assert mod.app.state.config["embedding_generator_url"] == "http://localhost:8001"

    def test_data_catalog_url_defaults_to_localhost_8003(self, clean_env):
        """data-catalog is legitimately a separate service (mock fixture
        service); keep default at :8003 which is what config-example.yaml
        and the demo runbook both use.
        """
        mod = _reload_main()
        assert mod.app.state.config["data_catalog_url"] == "http://localhost:8003"


class TestConfigOverrides:
    def test_ontology_catalog_url_override(self, clean_env):
        clean_env.setenv("ONTOLOGY_CATALOG_URL", "https://prod-catalog.example.com")
        mod = _reload_main()
        assert mod.app.state.config["ontology_catalog_url"] == "https://prod-catalog.example.com"

    def test_embedding_generator_url_override(self, clean_env):
        clean_env.setenv("EMBEDDING_GENERATOR_URL", "https://prod-embed.example.com")
        mod = _reload_main()
        assert mod.app.state.config["embedding_generator_url"] == "https://prod-embed.example.com"

    def test_llm_model_id_override(self, clean_env):
        clean_env.setenv("LLM_MODEL_ID", "us.anthropic.claude-sonnet-4-6")
        mod = _reload_main()
        assert mod.app.state.config["llm_model_id"] == "us.anthropic.claude-sonnet-4-6"


class TestGroundingLlmModelId:
    """The grounding rerank model is named by GROUNDING_LLM_MODEL_ID only.
    There is no built-in name: unset or empty, the config holds none and the
    model call is refused."""

    def test_no_built_in_name(self, clean_env):
        mod = _reload_main()
        assert mod.app.state.config["grounding_llm_model_id"] == ""

    def test_does_not_track_induction_model(self, clean_env):
        """Grounding is independent of LLM_MODEL_ID — setting the induction
        model does NOT name the grounding model."""
        clean_env.setenv("LLM_MODEL_ID", "global.anthropic.claude-sonnet-5")
        mod = _reload_main()
        assert mod.app.state.config["grounding_llm_model_id"] == ""

    def test_dedicated_override_wins(self, clean_env):
        clean_env.setenv("GROUNDING_LLM_MODEL_ID", "jp.anthropic.claude-haiku-4-5-20251001-v1:0")
        clean_env.setenv("LLM_MODEL_ID", "global.anthropic.claude-sonnet-5")
        mod = _reload_main()
        assert mod.app.state.config["grounding_llm_model_id"] == "jp.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_empty_value_stays_empty(self, clean_env):
        clean_env.setenv("GROUNDING_LLM_MODEL_ID", "")
        clean_env.setenv("LLM_MODEL_ID", "global.anthropic.claude-sonnet-5")
        mod = _reload_main()
        assert mod.app.state.config["grounding_llm_model_id"] == ""
