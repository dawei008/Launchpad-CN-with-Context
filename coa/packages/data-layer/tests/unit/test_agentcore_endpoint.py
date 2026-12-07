# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The AgentCore invoke URL follows the partition of the Lambda's region."""

from __future__ import annotations

import importlib
from unittest.mock import patch

import pytest

_COMMERCIAL_ENV = {
    "AGENTCORE_RUNTIME_ARN": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test",
    "AWS_REGION": "us-east-1",
    "ALLOWED_ORIGIN": "https://app.example.com",
    "ONTOLOGY_PROXY_LAMBDA_ARN": "arn:aws:lambda:us-east-1:123456789012:function:test-ontology-proxy",
}
_CHINA_ENV = {
    "AGENTCORE_RUNTIME_ARN": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/test",
    "AWS_REGION": "cn-northwest-1",
    "ALLOWED_ORIGIN": "https://app.example.com:8443",
    "ONTOLOGY_PROXY_LAMBDA_ARN": "arn:aws-cn:lambda:cn-northwest-1:123456789012:function:test-ontology-proxy",
}


def _reload_handler(env: dict[str, str]):
    """Reload the handler module so its import-time constants see ``env``."""
    with patch.dict("os.environ", env):
        from coa_data_layer import handler as handler_module

        return importlib.reload(handler_module)


@pytest.fixture
def restore_handler():
    """Leave the module with the constants the other test files imported it with."""
    yield
    _reload_handler(_COMMERCIAL_ENV)


@pytest.mark.unit
def test_commercial_invoke_url_is_the_stock_host(restore_handler):
    handler_module = _reload_handler(_COMMERCIAL_ENV)
    assert handler_module.AGENTCORE_ENDPOINT == "https://bedrock-agentcore.us-east-1.amazonaws.com"
    assert handler_module.INVOKE_URL == (
        "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
        "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A123456789012%3Aruntime%2Ftest"
        "/invocations?qualifier=DEFAULT"
    )


@pytest.mark.unit
def test_china_invoke_url_uses_the_china_dns_suffix(restore_handler):
    handler_module = _reload_handler(_CHINA_ENV)
    assert handler_module.AGENTCORE_ENDPOINT == "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn"
    assert handler_module.INVOKE_URL.startswith(
        "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/runtimes/arn%3Aaws-cn%3A"
    )
