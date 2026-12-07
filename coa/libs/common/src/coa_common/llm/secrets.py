# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The gateway API key: read from AWS Secrets Manager at run time, cached in process.

The key is held only in this module's memory. It is never logged, never written
to disk and never copied into an environment variable.
"""

from __future__ import annotations

import json
import threading
import time

import boto3
import structlog
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from coa_common.llm.errors import LLMConfigurationError

logger = structlog.get_logger(__name__)

# JSON secrets may name the key in any of these fields; the first present wins.
_JSON_KEY_FIELDS = ("api_key", "apiKey", "key")

# How long a failed read is remembered: a job that makes thousands of model calls must
# not make as many failing Secrets Manager calls.
_FAILURE_TTL_S = 30.0

_cache: dict[tuple[str, str], str] = {}
_failures: dict[tuple[str, str], tuple[float, str]] = {}
_lock = threading.Lock()


def _parse_secret(secret_string: str) -> str:
    """Extract the key from a secret that is a plain string or a JSON object."""
    text = secret_string.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            for field in _JSON_KEY_FIELDS:
                value = data.get(field)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            raise LLMConfigurationError(
                f"the API key secret is a JSON object without any of the fields {', '.join(_JSON_KEY_FIELDS)}"
            )
    if not text:
        raise LLMConfigurationError("the API key secret is empty")
    return text


def _fetch(secret_id: str, region: str) -> str:
    client = boto3.client(
        "secretsmanager",
        region_name=region,
        config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 3, "mode": "standard"}),
    )
    try:
        response = client.get_secret_value(SecretId=secret_id)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        raise LLMConfigurationError(
            f"cannot read the API key secret {secret_id!r} in {region}: {code} "
            "(the role needs secretsmanager:GetSecretValue on it)"
        ) from exc
    except BotoCoreError as exc:
        raise LLMConfigurationError(
            f"cannot read the API key secret {secret_id!r} in {region}: {type(exc).__name__}"
        ) from exc
    secret_string = response.get("SecretString")
    if not isinstance(secret_string, str):
        raise LLMConfigurationError("the API key secret has no SecretString (binary secrets are not supported)")
    return _parse_secret(secret_string)


def get_api_key(secret_id: str, region: str) -> str:
    """Return the API key held in ``secret_id``, reading Secrets Manager at most once per process.

    Raises:
        LLMConfigurationError: the secret cannot be read or has no usable value. A
            failed read is remembered for 30 s, so repeated calls do not repeat it.
    """
    cache_key = (secret_id, region)
    key = _cache.get(cache_key)
    if key is not None:
        return key
    with _lock:
        key = _cache.get(cache_key)
        if key is None:
            failure = _failures.get(cache_key)
            if failure is not None and failure[0] > time.monotonic():
                raise LLMConfigurationError(failure[1])
            try:
                key = _fetch(secret_id, region)
            except LLMConfigurationError as exc:
                _failures[cache_key] = (time.monotonic() + _FAILURE_TTL_S, str(exc))
                raise
            _failures.pop(cache_key, None)
            _cache[cache_key] = key
            # The secret's name is configuration, not a secret; the value is never logged.
            logger.info("llm_api_key_loaded", secret_id=secret_id, region=region)
    return key


def invalidate_api_key(secret_id: str, region: str) -> None:
    """Forget the cached key so the next call reads it again (used after a 401)."""
    with _lock:
        _cache.pop((secret_id, region), None)
        _failures.pop((secret_id, region), None)


def clear_api_key_cache() -> None:
    """Forget every cached key. For tests."""
    with _lock:
        _cache.clear()
        _failures.clear()
