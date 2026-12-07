"""hello-container — the hello-http agent packaged as a container (container_source kind).

Satisfies the Launchpad invoke contract with the bedrock-agentcore SDK:
`BedrockAgentCoreApp` serves POST /invocations + GET /ping on :8080, and the
`@app.entrypoint` receives the payload Launchpad sends —
``{"prompt": "...", "actor_id": "..."}``.

Model access follows the model-credential contract
(docs/cn/interfaces/model-credential.md): every model is served by a provider an
administrator registered — the model gateway, an OpenAI-compatible endpoint — and
the platform tells the runtime where it is. ``MODEL_ID`` names the model and
``LAUNCHPAD_MODEL_DESCRIPTOR`` (JSON, ``{model_id: descriptor}``) carries, for
every model this agent may call, the endpoint (``base_url``), the name the
endpoint knows the model by (``api_model_name``) and the AgentCore Identity
API-key credential provider holding the endpoint's key (``credential_provider``).
The key is never shipped with the code: the runtime exchanges its workload access
token for it with ``GetResourceApiKey`` — exactly what the generated Strands
templates do (``backend/app/templates/strands_agent/main.py.tmpl``, block
``<launchpad-model-helpers>``) — and sends it as the ``Authorization`` header of
one ``POST {base_url}/chat/completions``. Launchpad injects those variables and
grants the execution role the two Identity calls; nothing else is needed.

Falls back to a plain echo naming the reason when the key or the model is
unreachable, so the sample deploys and chats regardless.
"""

import json
import os
from urllib import request as _request

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from bedrock_agentcore.runtime.context import BedrockAgentCoreContext

# The platform always injects both. No default model and no default endpoint: a model
# exists only once an administrator registered it.
MODEL_ID = os.environ.get("MODEL_ID", "")
MODEL_DESCRIPTOR_ENV = "LAUNCHPAD_MODEL_DESCRIPTOR"
# A reasoning model spends its ceiling on reasoning first; under ~200 tokens the text
# can come back empty, so the platform never renders a ceiling below 256. At
# 1024 a puzzle-shaped prompt can still exhaust the budget inside the reasoning and the
# answer comes back as "" — 4096 leaves room for the text, and `_answer()` names the
# finish reason instead of returning nothing when it still happens.
MODEL_MAX_TOKENS = 4096
MODEL_TIMEOUT_S = 120

app = BedrockAgentCoreApp()

# The providers' API keys, per Identity credential provider — process memory only.
_PROVIDER_API_KEYS: dict[str, str] = {}


def _model_provider(model_id: str) -> dict:
    """The descriptor the platform injected for `model_id`: where it is served and which
    Identity credential provider holds the key."""
    raw = os.environ.get(MODEL_DESCRIPTOR_ENV, "").strip()
    if not raw:
        raise RuntimeError(
            f"{MODEL_DESCRIPTOR_ENV} is not set: the platform injects the model's endpoint "
            "and credential at deploy time; there is no default"
        )
    descriptors = json.loads(raw)
    if isinstance(descriptors, dict) and "model_id" in descriptors:
        descriptors = {descriptors["model_id"]: descriptors}
    row = descriptors.get(model_id) if isinstance(descriptors, dict) else None
    if not isinstance(row, dict):
        raise RuntimeError(
            f"model {model_id!r} has no descriptor in {MODEL_DESCRIPTOR_ENV}: redeploy the "
            "agent on a model of the current catalog"
        )
    return row


def _identity_client():
    from bedrock_agentcore.services.identity import IdentityClient

    return IdentityClient(os.environ.get("AWS_REGION", "cn-northwest-1"))


def _workload_access_token() -> str | None:
    """The Runtime-injected token (the invoke carried runtimeUserId — the platform
    always sends it); otherwise self-mint for this runtime's own workload identity
    (LAUNCHPAD_WORKLOAD_NAME, set from the second deploy on)."""
    try:
        injected = BedrockAgentCoreContext.get_workload_access_token()
    except Exception:
        injected = None
    if injected:
        return injected
    workload = os.environ.get("LAUNCHPAD_WORKLOAD_NAME", "")
    if not workload:
        return None
    return _identity_client().get_workload_access_token(workload)["workloadAccessToken"]


def _resolve_api_key(credential_provider: str) -> str:
    """The provider's API key from the Identity API-key provider `credential_provider`,
    fetched once per process.

    Raises instead of returning "" — a model call without the key would fail with an
    opaque 401.
    """
    cached = _PROVIDER_API_KEYS.get(credential_provider)
    if cached:
        return cached
    token = _workload_access_token()
    if not token:
        raise RuntimeError(
            "no workload access token: the invoke must carry runtimeUserId (the platform "
            "always sends it) or LAUNCHPAD_WORKLOAD_NAME must name this runtime's identity"
        )
    response = _identity_client().dp_client.get_resource_api_key(
        workloadIdentityToken=token, resourceCredentialProviderName=credential_provider
    )
    key = str(response.get("apiKey") or "")
    if not key:
        raise RuntimeError(f"GetResourceApiKey({credential_provider}) returned no apiKey")
    _PROVIDER_API_KEYS[credential_provider] = key
    return key


def _post_json(url: str, headers: dict, body: dict) -> dict:
    req = _request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers,
                           method="POST")
    with _request.urlopen(req, timeout=MODEL_TIMEOUT_S) as resp:  # noqa: S310 — https endpoint
        return json.loads(resp.read())


def _answer(prompt: str) -> str:
    provider = _model_provider(MODEL_ID)
    api_key = _resolve_api_key(str(provider["credential_provider"]))
    data = _post_json(
        str(provider["base_url"]).rstrip("/") + "/chat/completions",
        {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        {
            "model": str(provider["api_model_name"]),
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": MODEL_MAX_TOKENS,
        },
    )
    choice = (data.get("choices") or [{}])[0]
    # a reasoning model may return its reasoning separately; only `content` is the answer
    content = (choice.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    text = str(content or "")
    if text.strip():
        return text
    # no text at all — the model stopped (usually `length`, the whole budget
    # spent on reasoning) before writing the answer. Say so: an empty `{"result": ""}` is
    # a silent turn in the console.
    finish_reason = str(choice.get("finish_reason") or "unknown")
    return (
        f"[no answer — the model stopped ({finish_reason}) before producing text; "
        f"MODEL_MAX_TOKENS={MODEL_MAX_TOKENS}: raise it or shorten the prompt]"
    )


@app.entrypoint
def invoke(payload):
    prompt = str(payload.get("prompt", ""))
    try:
        return {"result": _answer(prompt)}
    except Exception as exc:  # no key / no model access / throttling — echo instead of 500
        # A 401/403 from the endpoint means the cached key is stale (rotated): drop it so
        # the next turn re-exchanges the workload token instead of echoing forever.
        _PROVIDER_API_KEYS.clear()
        reason = f"{type(exc).__name__}: {exc}".strip(": ")
        return {"result": f"[echo — model unavailable ({MODEL_ID or 'no MODEL_ID'}): {reason}] {prompt}"}


if __name__ == "__main__":
    app.run()
