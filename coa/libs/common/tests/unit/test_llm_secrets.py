# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The API key loader: one Secrets Manager read per process, value never logged."""

from __future__ import annotations

import json
import os

import pytest
import structlog
from coa_common.llm import LLMConfigurationError, secrets

_KEY = "sk-unit-test-value"  # nosec B105 - a fixed test value

pytestmark = pytest.mark.unit


class _FakeSecretsManager:
    def __init__(self, secret_string):
        self.secret_string = secret_string
        self.calls = []

    def get_secret_value(self, **kwargs):
        self.calls.append(kwargs)
        if self.secret_string is None:
            return {"SecretBinary": b"x"}
        return {"SecretString": self.secret_string}


@pytest.fixture
def secrets_manager(monkeypatch):
    secrets.clear_api_key_cache()
    fake = _FakeSecretsManager(_KEY)
    created = []

    def _client(service, **kwargs):
        created.append((service, kwargs.get("region_name")))
        return fake

    monkeypatch.setattr(secrets.boto3, "client", _client)
    fake.created = created
    yield fake
    secrets.clear_api_key_cache()


def test_plain_string_secret_is_read_once_and_cached(secrets_manager):
    assert secrets.get_api_key("coa/llm-key", "cn-northwest-1") == _KEY
    assert secrets.get_api_key("coa/llm-key", "cn-northwest-1") == _KEY
    assert secrets_manager.calls == [{"SecretId": "coa/llm-key"}]
    assert secrets_manager.created == [("secretsmanager", "cn-northwest-1")]


@pytest.mark.parametrize("field", ["api_key", "apiKey", "key"])
def test_json_secret(secrets_manager, field):
    secrets_manager.secret_string = json.dumps({field: f" {_KEY} "})
    assert secrets.get_api_key("arn-like-id", "us-east-1") == _KEY


def test_json_secret_without_a_key_field(secrets_manager):
    secrets_manager.secret_string = '{"password": "x"}'
    with pytest.raises(LLMConfigurationError, match="api_key"):
        secrets.get_api_key("id", "us-east-1")


@pytest.mark.parametrize("value", ["", "   ", None])
def test_empty_or_binary_secret(secrets_manager, value):
    secrets_manager.secret_string = value
    with pytest.raises(LLMConfigurationError):
        secrets.get_api_key("id", "us-east-1")


def test_invalidate_forces_a_new_read(secrets_manager):
    secrets.get_api_key("id", "us-east-1")
    secrets.invalidate_api_key("id", "us-east-1")
    secrets_manager.secret_string = "rotated"
    assert secrets.get_api_key("id", "us-east-1") == "rotated"
    assert len(secrets_manager.calls) == 2


def test_key_is_not_logged_and_not_put_in_the_environment(secrets_manager):
    before = dict(os.environ)
    with structlog.testing.capture_logs() as logs:
        secrets.get_api_key("coa/llm-key", "us-east-1")
    assert _KEY not in repr(logs)
    assert logs[0]["event"] == "llm_api_key_loaded"
    assert dict(os.environ) == before
    assert _KEY not in os.environ.values()


def _client_error(code: str):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": "denied for arn:aws:iam::1:role/x"}}, "GetSecretValue")


def test_unreadable_secret_is_a_configuration_error_and_is_not_retried_on_every_call(monkeypatch):
    secrets.clear_api_key_cache()
    calls = []

    class _Denied:
        def get_secret_value(self, **kwargs):
            calls.append(kwargs)
            raise _client_error("AccessDeniedException")

    monkeypatch.setattr(secrets.boto3, "client", lambda *a, **k: _Denied())
    for _ in range(3):
        with pytest.raises(LLMConfigurationError, match="cannot read the API key secret 'coa/llm-key'.*AccessDenied"):
            secrets.get_api_key("coa/llm-key", "cn-northwest-1")
    assert len(calls) == 1  # the failure is remembered for a short while
    # After the failure expires, or after an explicit invalidation, it is read again.
    secrets.invalidate_api_key("coa/llm-key", "cn-northwest-1")
    with pytest.raises(LLMConfigurationError):
        secrets.get_api_key("coa/llm-key", "cn-northwest-1")
    assert len(calls) == 2
    secrets.clear_api_key_cache()


def test_failure_memory_expires(monkeypatch):
    secrets.clear_api_key_cache()
    state = {"fail": True, "calls": 0}

    def _fetch(_secret_id, _region):
        state["calls"] += 1
        if state["fail"]:
            raise LLMConfigurationError("cannot read the API key secret")
        return _KEY

    monkeypatch.setattr(secrets, "_fetch", _fetch)
    with pytest.raises(LLMConfigurationError):
        secrets.get_api_key("id", "us-east-1")
    state["fail"] = False
    monkeypatch.setattr(secrets, "_FAILURE_TTL_S", 0.0)
    secrets._failures.clear()
    assert secrets.get_api_key("id", "us-east-1") == _KEY
    secrets.clear_api_key_cache()
