# Interface: model credential

Every model call in the CN build goes through a **model gateway** — an OpenAI-compatible
endpoint (LiteLLM) an administrator registers under Settings → Model Providers — with that
provider's API key. Nothing is built in: no provider, no model, no key parameter on the
host, no model call to an AWS model API, and no IAM role in `aws-cn` is granted a
model-invocation action. Which models the gateway serves (and where they run) is the
gateway's business; Launchpad sees an endpoint, a model name and a key.

> **Environment-scoped names:** every model credential carries the environment
> name — Identity API-key provider `launchpad-<provider>-<env>`, SSM parameter
> `launchpad-<provider>-<env>-api-key` (a member's personal provider:
> `launchpad-user-<uid>-<provider>-<env>[-api-key]`; the one parameter read beside these is
> the operator's own that a deployment named for the model gateway's key, read only —
> [model-registry.md](model-registry.md)). Several environments share one account's
> Identity vault and Parameter Store, so an unsuffixed name would be every environment's key
> at once. The one rule is `backend/app/core/model_credential_names.py`: there is no
> unsuffixed form (an empty environment name is refused), and every call that creates,
> rotates, reads, writes or deletes one of these objects checks the name is this
> environment's first. `<env>` below stands for `Settings.env_name` (`LAUNCHPAD_ENV_NAME`).

## Catalog (`backend/app/schemas/agent.py`, `schemas/model_catalog.py`)
The catalog is the registry's published snapshot ([model-registry.md](model-registry.md)):
exactly the rows an administrator registered, in registration order. A fresh environment has
an **empty** catalog.

| name | value |
|---|---|
| `allowed_model_ids()` | the enabled chat rows' ids (`<provider>.<api model name>`); `()` while nothing is registered |
| `agent_default_model_id()` | the `agent_default` model role; `""` while no model was chosen for it |
| `MIN_MODEL_MAX_TOKENS` | `256` — a reasoning model spends its ceiling on reasoning first; below ~200 the text block is empty |
| `default_runtime_max_tokens(model_id)` | the row's `default_max_tokens` (8192 unless the administrator set another); an id outside the catalog keeps `DEFAULT_RUNTIME_MAX_TOKENS` (4096) |
| refusals | `model.none_registered` (the catalog is empty — the message names Settings → Model Providers), `model.default_unset` (no model named and no default chosen — names the Model roles tab), `model.not_allowed` (an id outside the catalog), `model.tools_unsupported` (a row without function calling named as an agent's model), `model.provider_unconfigured` (the provider has no key in this workspace); 422 on the API. The request-time guards are listed in [model-registry.md](model-registry.md) §3 |

`AgentSpec` carries `model_id` and nothing else about the model. A stored spec that has a
`model_source`, `model_region`, `model_credential` or `reasoning_effort` key keeps parsing
(the keys are dropped); a request naming one is refused (`extra_forbidden`).

Embeddings are registry rows of kind `embedding` on the same kind of provider; the active
one is the `embedding` model role. No embedding model is built in either: long-term memory
and knowledge bases are refused at the request boundary (`embedding.none_registered`) until
one is registered.

## Environment variables
| name | who sets it | who reads it |
|---|---|---|
| `LAUNCHPAD_<PROVIDER>_API_KEY` | optional: the operator's shell / the hub's env file, for a workspace-scope provider | the bootstrap's environment pass (`ensure_provider_credentials`) and the hub's own calls (`aws_clients.provider_api_key`) — a fallback beside the key registered from SSM or typed in the console |
| `LAUNCHPAD_MODEL_DESCRIPTOR` | `deployer/byoc.py` (BYOC only): JSON `{model_id: descriptor}` for the spec's allowed models | BYOC code (`samples/byoc`) — endpoint, upstream model name and credential provider of each model |
| `LAUNCHPAD_MEMORY_EMBEDDING` | `deployer/environment.py`: the active embedding row's descriptor, when the agent has the memory substrate or a knowledge base and a row exists | the rendered memory library (`memory_runtime.py.tmpl`) |
| `LAUNCHPAD_WORKLOAD_NAME` | `deployer/environment.py` from the second deploy on (= runtime id = workload identity name) | templates' self-mint fallback `GetWorkloadAccessToken` |

The host template (`infra/ec2/launchpad-cn-ec2.yaml`) has no provider-key parameter and the
boot path writes no provider key into `/etc/launchpad/env`.

## Bootstrap (`model-credential`)
Workspace: `STAGE_ORDER = [validate-access, iam, model-credential, storage, codebuild, gateway, observability, finalize]`.
Two passes, both optional per provider: the **environment pass**
(`ensure_provider_credentials`: one Identity API-key provider per registry row whose host
variable is exported) and the **registry pass** (`ensure_registry_credentials`: every row is
read from its SSM parameter and registered in Identity). A provider without a key is
reported `configured: false` with one log line; nothing raises, and an empty registry is a
no-op ("no model provider registered yet").
`GetApiKeyCredentialProvider(name)` → absent: `CreateApiKeyCredentialProvider(name, apiKey)`;
present: `UpdateApiKeyCredentialProvider(name, apiKey)` (rotation in place, no redeploy).
Written to `config/launchpad.yaml` / `Workspace.resources`:
```yaml
resources:
  model_credentials:
    <provider>: {name: launchpad-<provider>-<env>, arn: …, secret_arn: …, configured: true}
```

## Runtime contract (`_resolve_api_key()`)
Rendered into `strands_agent`, `strands_a2a_agent`, the Harness `model/load.py` and the
evaluation worker (one block, sliced by `templates/model_support.py`):
```python
def _resolve_api_key(credential_provider: str) -> str:
    # 1. token = BedrockAgentCoreContext.get_workload_access_token()  (Runtime-injected; the
    #    platform sends runtimeUserId on EVERY invoke — gateway_support.runtime_user_id)
    #    or IdentityClient(AWS_REGION).get_workload_access_token(LAUNCHPAD_WORKLOAD_NAME)
    # 2. IdentityClient(AWS_REGION).dp_client.get_resource_api_key(
    #        workloadIdentityToken=token,
    #        resourceCredentialProviderName=credential_provider)["apiKey"]
    # 3. cached in-process per provider, RuntimeError (never "") when no token / no apiKey
def _launchpad_chat_model(*, model_id: str, **config):
    provider = _model_provider(model_id)   # the row inlined at render (MODEL_PROVIDERS /
                                           # MODEL_DESCRIPTORS); unknown id → RuntimeError
    return OpenAIModel(client_args={"base_url": provider["base_url"],
                                    "api_key": _resolve_api_key(provider["credential_provider"])},
                       model_id=provider["api_model_name"], params={...}, stream=...)
build_model() == _launchpad_chat_model(model_id=MODEL_ID, max_tokens=MODEL_MAX_TOKENS)  # ≥ 256
```
The key is a client argument only — never exported to the environment, written or logged.
Streams: events carrying `reasoning` / `reasoningText` are dropped; only `data` becomes `delta`.

## Tool schemas
Every model a generated runtime builds normalizes the tool specs it is handed before they
reach the provider. The strands_tools code-interpreter schema carries pydantic's
discriminated `oneOf` on `action` and `format: binary` on `FileContent.blob`. Some models
refuse both and reject every turn of an agent with that builtin (Kimi K3 does; GLM 5.3
accepts them).
- **Rules**, applied recursively to `inputSchema.json`: `oneOf` → `anyOf` (beside an existing
  `anyOf` it becomes an `allOf` conjunct); `discriminator` is removed; `format` is removed
  only when it is `binary` or `byte` (`date-time`, `uri` … stay). Property names and the data
  keywords (`enum`, `const`, `default`, `examples`, `required`) are never rewritten. The
  rewrite is pure and idempotent, and it never raises: an unexpected shape passes through
  unchanged.
- **Model-agnostic by design** (no per-model flag, no catalog field): the rewrite only
  loosens what the model is told. The tools still validate their own input.
- **One source:** `backend/app/templates/tool_schema.py` (stdlib only). The hub imports it.
  `__LAUNCHPAD_TOOL_SCHEMA_SOURCE__` inlines its text into the model-helpers block of
  `strands_agent/main.py.tmpl`, and `_launchpad_chat_model` returns
  `launchpad_normalize_model_tool_schemas(model)`. That wrapper replaces the instance's
  `stream`, the call every Agent turn and the model's `structured_output` make with
  `tool_specs`. Every runtime's model code is sliced from that block, so all of them are
  covered: zip runtime `build_model()`, the Harness `model/load.py` (`load_model()`, every
  `Agent(model=…)` in the bundle), the A2A
  runtime and the evaluation worker's `judge_model`. On the hub, `aws_clients.build_chat_model`
  wraps its `OpenAIModel` the same way. The worker's release digest lists
  `tool_schema`. System presets deploy as `harness` / `zip_runtime` and get it through those
  paths. The BYOC samples build no Strands model with tools and are not wrapped.
- **In the bundle:** the normalizer is part of the rendered bundle. A running runtime keeps
  the code it was packaged with until its next deploy re-renders the bundle.
- Tests: `backend/tests/test_tool_schema_normalizer.py` (on the captured code_interpreter
  schema, `tests/fixtures/code_interpreter_input_schema.json`) and
  `backend/tests/test_tool_schema_runtime_wiring.py`. The second renders a Harness agent with
  code-interpreter, KB, gateway and skills, builds its Agent offline on real strands, and
  asserts on the ConverseStream `toolConfig`.

## IAM (per-agent role, `agent_iam._model_credential_statements`, unconditional)
```json
{"Sid": "ModelCredentialApiKey", "Effect": "Allow",
 "Action": ["bedrock-agentcore:GetResourceApiKey", "bedrock-agentcore:GetWorkloadAccessToken"],
 "Resource": ["arn:<partition>:bedrock-agentcore:<region>:<account>:token-vault/default",
              "arn:<partition>:bedrock-agentcore:<region>:<account>:workload-identity-directory/default",
              "arn:<partition>:bedrock-agentcore:<region>:<account>:workload-identity-directory/default/workload-identity/<runtime-name-base>_??????-*",
              "arn:<partition>:bedrock-agentcore:<region>:<account>:token-vault/default/apikeycredentialprovider/launchpad-*-<env>"]},
{"Sid": "ModelCredentialVaultSecret", "Effect": "Allow", "Action": ["secretsmanager:GetSecretValue"],
 "Resource": ["arn:<partition>:secretsmanager:<region>:<account>:secret:bedrock-agentcore-identity!default/apikey/launchpad-*-<env>-*"]}
```
The provider family is this environment's `launchpad-*-<env>` (`agent_iam.model_credential_providers`),
never the account-wide `launchpad-*`; a spec names no credential of its own, so no other name
is ever listed. Identity authorises the provider read at the vault level
(below), so the Secrets Manager statement is the one that keeps another
environment's keys out of reach.
Build ARNs with `ctx.arn(...)` (partition.md); never literals.

## Hub-side calls
`aws_clients.build_chat_model(model_id, *, max_tokens, temperature, read_timeout_s,
principal)` — the one constructor of a hub-side model (judges, the simulated-user actor,
recommendations, failure detection): an `OpenAIModel` on the row's endpoint with the
provider's key from `aws_clients.provider_api_key(provider)`.

Whether the HUB holds a registry provider's key is one predicate on the registry row,
`ProviderRow.hub_holds_key()`: the row needs its key facts (a key registered
from its SSM parameter or typed in the console — the only licence for the hub's
`GetParameter`) or its `credential_env` exported in the hub process. The per-workspace
`resources.model_credentials[<name>]` record written by the bootstrap answers a different
question — whether THAT workspace's Identity vault holds the key its runtimes read — and is
never a hub decision (`model-registry.md` §8.2).

## Memory extraction and embeddings
- **Extractor Lambda / ingest** (no workload identity, so it cannot call
  `GetResourceApiKey` the way a runtime does). Every message carries the descriptors of the
  models it needs — `extract_model` (the `memory_extract` role's row) and `embedding` (the
  active embedding row): endpoint, upstream model name, credential provider. The Lambda has
  **no model of its own** (no model, region or credential variable in its environment); a
  message without descriptors is a permanent failure (`ModelResolutionError`), never a
  fallback. For a descriptor's provider, `handler.resolve_bearer(control, secrets,
  provider_name)` does the exchange a workload identity hides, by hand, in two calls:
  (1) `control.get_api_key_credential_provider(name=…)` on a `bedrock-agentcore-control`
  client → `apiKeySecretArn`; (2) the Secrets Manager read of that secret ARN →
  `SecretString`, parsed by `_secret_to_bearer()`. The key is cached in-process by provider
  name and used as the bearer of `POST {base_url}/chat/completions` (`OpenAIChat`) and
  `POST {base_url}/embeddings` (`OpenAIEmbedder`). The execution role
  (`infra/stacks/memory_stack.py`) grants exactly those two calls — Sid
  `ModelCredentialProvider` (`bedrock-agentcore:GetApiKeyCredentialProvider` on
  **`token-vault/default`** and the family
  `token-vault/default/apikeycredentialprovider/launchpad-*-<env>`) and Sid
  `ModelCredentialVaultSecret` (`secretsmanager:GetSecretValue` on
  `secret:bedrock-agentcore-identity!default/apikey/launchpad-*-<env>-*`); a stack without an
  environment name gets neither statement.
  **Vault-level authorisation:** Identity authorises `GetApiKeyCredentialProvider` against the
  token *vault* ARN, not the provider ARN the call names; the vault-level resource is therefore
  mandatory and the provider family is kept alongside. Guarded by
  `infra/tests/test_memory_stack.py::test_extractor_may_read_the_credential_provider_at_the_token_vault_level`.
  Rotation needs no Lambda redeploy; a 401/403 from the endpoint drops the cached entry and
  re-resolves once.
- **Runtime-side memory library** (`memory_runtime.py.tmpl`): embeds recall and KB queries
  with `OpenAICompatibleEmbedder` built from `LAUNCHPAD_MEMORY_EMBEDDING` (the key through the
  template's `_resolve_api_key`, one re-resolve on 401 / 403) and stamps its `memory_extract`
  messages with the same descriptor. Baked in at deploy: an agent deployed while no embedding
  model was registered has no descriptor — its recall / KB tools answer with a line saying so
  and the agent must be **redeployed** after one is registered.
- **Same vectors behind another row.** The reindex guard
  (`embedding_guard.vectors_compatible`) lets the active embedding row change with documents
  in place when the new row has the SAME `api_model_name` and dimension (the same upstream
  model registered on another provider row); any other change needs an empty substrate
  (`409 embedding.reindex_required`). The fixed vector indices are created with the active
  row's dimension, or 1024 while none is registered.

## Harness and system presets
- The self-built Harness slices the same model block (`templates/model_support.py`); the
  per-agent IAM statements and environment are method-agnostic.
- A system preset follows the `agent_default` role at install / repair unless an
  administrator pinned its model; while the role is unset the install is refused with
  `model.default_unset`.

## BYOC samples
`samples/byoc/hello-http/main.py` and `hello-container/main.py` (identical code) read
`MODEL_ID` and `LAUNCHPAD_MODEL_DESCRIPTOR`, exchange the workload token for the descriptor's
provider key (`GetResourceApiKey`) and `POST {base_url}/chat/completions`.
`samples/byoc/check.sh` runs the hermetic proof (`samples/byoc/tests/`); see
`samples/byoc/README.md` § *Model access*.

## Deletion guard
`DELETE /api/identity/connections/{kind}/{name}` refuses a provider that is in use as a model
credential with `409 identity.in_use`: `services/identity_providers.model_credential_references`
collects the model registry providers (`model_providers.credential_provider`, hub-wide) that
name it — at most 20 ids in `detail.referenced_by` (`{type: model_provider, id, name}`),
`detail.total` and `detail.truncated`. An agent names a model, never a credential, so agents
are not referrers (a `model_credential` key in a stored spec pins nothing).
The check runs after the tool-auth / gateway-target guard and **before** the external rule,
so a registry provider's `launchpad-<provider>-<env>` answers `identity.in_use`; a vault-only
provider nobody names stays `identity.external_connection`.
