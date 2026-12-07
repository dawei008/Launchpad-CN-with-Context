"""Hermetic tests for the BYOC samples' model path.

No AWS, no network, no real SDK: the ``bedrock_agentcore`` modules the samples import are
replaced by recording fakes *before* each sample is loaded and the one HTTP call is
replaced by a recorder, so the tests prove the contract the code exercises — the model's
endpoint and credential provider come from ``LAUNCHPAD_MODEL_DESCRIPTOR``, the Runtime
workload token is exchanged with ``GetResourceApiKey`` on that provider, the key travels
only as the ``Authorization`` header of ``POST {base_url}/chat/completions`` and the model
is addressed by the name its endpoint knows — plus the echo fallback and the cache
behaviour. Run via ``samples/byoc/check.sh``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

SAMPLES = Path(__file__).resolve().parents[1]
MAINS = [SAMPLES / "hello-http" / "main.py", SAMPLES / "hello-container" / "main.py"]
MODEL_ID = "litellm.kimi-k3"
DESCRIPTOR = {MODEL_ID: {
    "model_id": MODEL_ID, "kind": "openai_compatible",
    "base_url": "https://gateway.example/v1/", "api_model_name": "kimi-k3",
    "credential_provider": "launchpad-litellm-v3",
}}


class Recorder:
    """Everything the fakes observed, asserted on by the tests."""

    def __init__(self) -> None:
        self.injected_token: str | None = None
        self.identity_regions: list[str] = []
        self.api_key_calls: list[dict] = []
        self.minted_workloads: list[str] = []
        self.api_key = "k-test-123"
        self.posts: list[dict] = []
        self.post_error: Exception | None = None
        self.finish_reason = "stop"
        self.content: object = "Hello from the model"

    def post(self, url: str, headers: dict, body: dict) -> dict:
        self.posts.append({"url": url, "headers": dict(headers), "body": body})
        if self.post_error is not None:
            raise self.post_error
        return {"choices": [{"message": {"content": self.content,
                                         "reasoning_content": "thinking…"},
                             "finish_reason": self.finish_reason}]}


def _fake_modules(rec: Recorder) -> dict[str, types.ModuleType]:
    """Minimal stand-ins for the SDK surface the samples touch."""
    runtime = types.ModuleType("bedrock_agentcore.runtime")

    class BedrockAgentCoreApp:
        def entrypoint(self, fn):
            self.handler = fn
            return fn

        def run(self):  # pragma: no cover — never called in tests
            raise AssertionError("app.run() must not run under test")

    runtime.BedrockAgentCoreApp = BedrockAgentCoreApp

    context = types.ModuleType("bedrock_agentcore.runtime.context")

    class BedrockAgentCoreContext:
        @classmethod
        def get_workload_access_token(cls):
            return rec.injected_token

    context.BedrockAgentCoreContext = BedrockAgentCoreContext

    identity = types.ModuleType("bedrock_agentcore.services.identity")

    class _DataPlane:
        def get_resource_api_key(self, **kwargs):
            rec.api_key_calls.append(kwargs)
            return {"apiKey": rec.api_key}

    class IdentityClient:
        def __init__(self, region):
            rec.identity_regions.append(region)
            self.dp_client = _DataPlane()

        def get_workload_access_token(self, workload_name):
            rec.minted_workloads.append(workload_name)
            return {"workloadAccessToken": f"minted-for-{workload_name}"}

    identity.IdentityClient = IdentityClient

    pkg = types.ModuleType("bedrock_agentcore")
    services = types.ModuleType("bedrock_agentcore.services")
    return {
        "bedrock_agentcore": pkg,
        "bedrock_agentcore.runtime": runtime,
        "bedrock_agentcore.runtime.context": context,
        "bedrock_agentcore.services": services,
        "bedrock_agentcore.services.identity": identity,
    }


@pytest.fixture(params=MAINS, ids=[p.parent.name for p in MAINS])
def sample(request, monkeypatch):
    """Load one sample's ``main.py`` fresh (its key cache starts empty) over the fakes."""
    rec = Recorder()
    for name, module in _fake_modules(rec).items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delenv("LAUNCHPAD_WORKLOAD_NAME", raising=False)
    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    monkeypatch.setenv("MODEL_ID", MODEL_ID)
    monkeypatch.setenv("LAUNCHPAD_MODEL_DESCRIPTOR", json.dumps(DESCRIPTOR))
    path: Path = request.param
    spec = importlib.util.spec_from_file_location(f"byoc_sample_{path.parent.name}_{id(rec)}", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_post_json", rec.post)
    return module, rec


def test_both_samples_share_one_model_path():
    """hello-container is hello-http in a Dockerfile — only the docstring title differs."""
    http, container = (p.read_text(encoding="utf-8").splitlines() for p in MAINS)
    assert http[1:] == container[1:]
    assert http[0] != container[0]


def test_workload_token_is_exchanged_for_the_key_and_the_model_called_on_its_endpoint(sample):
    module, rec = sample
    rec.injected_token = "runtime-injected-token"

    out = module.invoke({"prompt": "Hello", "actor_id": "member"})

    assert out == {"result": "Hello from the model"}  # the reasoning is not the answer
    assert rec.api_key_calls == [
        {
            "workloadIdentityToken": "runtime-injected-token",
            "resourceCredentialProviderName": "launchpad-litellm-v3",
        }
    ]
    assert rec.identity_regions == ["cn-northwest-1"]  # Identity lives in the runtime's region
    assert rec.minted_workloads == []  # the injected token wins; no self-mint
    (post,) = rec.posts
    assert post["url"] == "https://gateway.example/v1/chat/completions"
    assert post["headers"]["Authorization"] == "Bearer k-test-123"
    assert post["body"]["model"] == "kimi-k3"  # the endpoint's name, not the Launchpad id
    assert post["body"]["max_tokens"] >= 256
    assert post["body"]["messages"] == [{"role": "user", "content": "Hello"}]
    # the key is a header argument only — never exported to the environment
    assert "k-test-123" not in json.dumps(dict(os.environ))


def test_key_is_fetched_once_per_process(sample):
    module, rec = sample
    rec.injected_token = "tok"
    module.invoke({"prompt": "one"})
    module.invoke({"prompt": "two"})
    assert len(rec.api_key_calls) == 1
    assert len(rec.posts) == 2


def test_self_mints_a_token_from_the_workload_name_when_none_is_injected(sample, monkeypatch):
    module, rec = sample
    rec.injected_token = None
    monkeypatch.setenv("LAUNCHPAD_WORKLOAD_NAME", "hello_http_abc123")

    out = module.invoke({"prompt": "Hi"})

    assert out == {"result": "Hello from the model"}
    assert rec.minted_workloads == ["hello_http_abc123"]
    assert rec.api_key_calls[0]["workloadIdentityToken"] == "minted-for-hello_http_abc123"


def test_echo_fallback_names_the_reason_when_no_token_is_available(sample):
    module, rec = sample
    rec.injected_token = None  # and no LAUNCHPAD_WORKLOAD_NAME

    out = module.invoke({"prompt": "Hello"})

    text = out["result"]
    assert text.startswith(f"[echo — model unavailable ({MODEL_ID}): ")
    assert "RuntimeError: no workload access token" in text
    assert text.endswith("] Hello")
    assert rec.posts == []  # never reached the endpoint


def test_model_error_echoes_and_drops_the_cached_key(sample):
    module, rec = sample
    rec.injected_token = "tok"
    rec.post_error = RuntimeError("401 stale key")

    out = module.invoke({"prompt": "Hello"})
    assert "RuntimeError: 401 stale key" in out["result"]

    rec.post_error = None
    assert module.invoke({"prompt": "again"}) == {"result": "Hello from the model"}
    assert len(rec.api_key_calls) == 2  # re-exchanged after the failure


def test_reasoning_only_answer_names_the_finish_reason_instead_of_returning_nothing(sample):
    """A reasoning model can spend the whole token budget on reasoning and return
    no text; ``{"result": ""}`` would be a silent turn in the console. The sample
    names the finish reason (and asks for a budget that leaves room for the text)."""
    module, rec = sample
    rec.injected_token = "tok"
    rec.content = None
    rec.finish_reason = "length"

    out = module.invoke({"prompt": "A puzzle"})

    text = out["result"]
    assert text, "an empty result is a silent turn"
    assert text.startswith("[no answer — the model stopped (length) before producing text")
    assert f"MODEL_MAX_TOKENS={module.MODEL_MAX_TOKENS}" in text
    assert module.MODEL_MAX_TOKENS >= 4096
    (post,) = rec.posts
    assert post["body"]["max_tokens"] == module.MODEL_MAX_TOKENS


def test_a_list_of_content_parts_is_joined(sample):
    module, rec = sample
    rec.injected_token = "tok"
    rec.content = [{"type": "text", "text": "Hello from "}, {"type": "text", "text": "the model"}]
    assert module.invoke({"prompt": "Hi"}) == {"result": "Hello from the model"}


@pytest.mark.parametrize("descriptor, reason", [
    (None, "LAUNCHPAD_MODEL_DESCRIPTOR is not set"),
    (json.dumps({"other.model": DESCRIPTOR[MODEL_ID]}), "has no descriptor"),
])
def test_without_the_injected_descriptor_there_is_no_default_endpoint(
        sample, monkeypatch, descriptor, reason):
    """The platform always injects the model's descriptor. Run without it (or without this
    model's), the sample must not reach for a default endpoint or credential: no Identity
    call and no HTTP call are made and the echo names what is missing."""
    module, rec = sample
    rec.injected_token = "tok"
    if descriptor is None:
        monkeypatch.delenv("LAUNCHPAD_MODEL_DESCRIPTOR")
    else:
        monkeypatch.setenv("LAUNCHPAD_MODEL_DESCRIPTOR", descriptor)

    out = module.invoke({"prompt": "Hello"})

    assert rec.api_key_calls == [] and rec.posts == []
    assert reason in out["result"]
