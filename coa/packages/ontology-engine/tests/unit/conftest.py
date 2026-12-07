# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Ontology-engine unit test configuration."""

import os

# The deployment's metric namespace prefix (coa_common.metrics). Without it no
# metric is published, so the tests that read emitted metrics need it. Overwrite,
# don't setdefault: an inherited value would change the namespaces asserted.
os.environ["COA_METRIC_NAMESPACE_PREFIX"] = "coa-test"

# The model gateway, as every deployment sets it: ``coa_ontology.main`` refuses to be
# imported without it. No request is sent to this address; tests that call a model
# point these variables at a local fake (``coa_llm_testing.use_fake_provider``).
os.environ["COA_LLM_BASE_URL"] = "https://model-gateway.invalid/v1"
os.environ["COA_LLM_API_KEY_SECRET_ARN"] = "arn:aws:secretsmanager:us-east-1:123456789012:secret:model-gateway-key"  # nosec B105 - a name
# The model names, which have no built-in value either: every deployment names its own.
os.environ["LLM_MODEL_ID"] = "test-induction-model"
os.environ["GROUNDING_LLM_MODEL_ID"] = "test-grounding-model"
os.environ["DESCRIPTION_LLM_MODEL_ID"] = "test-description-model"
os.environ["BEDROCK_EMBED_MODEL_ID"] = "test-embed-model"
