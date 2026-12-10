# BYOC samples — Bring Your Own Code

Two minimal agents that satisfy the Launchpad BYOC runtime contract:

- ARM64 (aarch64) · port **8080** · `POST /invocations` + `GET /ping`
- invoke payload: `{"prompt": "...", "actor_id": "..."}`
- response: any JSON (or SSE). `{"result": "..."}` is the convention the
  samples follow; `response` / `answer` / `output` / `text` / `message` /
  `content` are read too, a body with none of them is shown verbatim as JSON,
  and `{"error": "..."}` renders as a failed turn.
- the `bedrock-agentcore` SDK (`BedrockAgentCoreApp` + `@app.entrypoint`)
  implements all of the above.

Both call the model named by env `MODEL_ID` on the endpoint the platform tells them
about and fall back to an echo that names the reason when the key or the model is
unreachable, so they deploy and chat regardless.

## Model access — the model-credential contract

Every model is served by a provider an administrator registered under Settings →
Model Providers — the model gateway, an OpenAI-compatible endpoint. A BYOC agent
never guesses where that is: the deployer injects it. The samples follow the same
contract as every runtime Launchpad generates
([docs/cn/interfaces/model-credential.md](../../docs/cn/interfaces/model-credential.md)):

| env var (injected by the deployer) | sample reads it as |
|---|---|
| `MODEL_ID` | the catalog model to call (the agent's primary model) |
| `LAUNCHPAD_MODEL_DESCRIPTOR` | JSON `{model_id: descriptor}` for every model the agent may call: `base_url` (the endpoint), `api_model_name` (the name the endpoint knows the model by) and `credential_provider` (the AgentCore Identity API-key provider holding the endpoint's key) |
| `LAUNCHPAD_WORKLOAD_NAME` | self-mint fallback when an invoke carries no workload token (set from the second deploy on) |

Per turn the sample (`main.py`):

1. looks `MODEL_ID` up in `LAUNCHPAD_MODEL_DESCRIPTOR`;
2. takes the Runtime-injected **workload access token**
   (`BedrockAgentCoreContext.get_workload_access_token()`; the platform sends
   `runtimeUserId` on every invoke), or mints one for `LAUNCHPAD_WORKLOAD_NAME`;
3. exchanges it once per process with **`GetResourceApiKey`** on the descriptor's
   `credential_provider` (`IdentityClient(AWS_REGION).dp_client`) — the key is
   never baked into the zip or image and never exported to the environment;
4. sends one `POST {base_url}/chat/completions` with `Authorization: Bearer <key>`,
   `model` = the descriptor's `api_model_name` and `max_tokens ≥ 256` (a reasoning
   model reasons first; a smaller ceiling can return no text), and returns the
   message `content` — the reasoning is not the answer.

The per-agent execution role Launchpad creates already grants exactly the two
Identity calls (`GetWorkloadAccessToken`, `GetResourceApiKey`, scoped to this
environment's model credentials) — nothing to configure. A failure anywhere on
that path echoes `[echo — model unavailable (<model>): <Reason>] <prompt>` and
drops the cached key so the next turn re-exchanges it (key rotation needs no
redeploy).

Launchpad sets `MODEL_ID` for you: the wizard's **Allowed models** list
(`spec.byoc.allowed_models` via the API; without the list, just `spec.model_id`)
is restricted to the model catalog (the models registered under Settings → Model
Providers; anything else is refused with `model.not_allowed`). The deployer injects the primary (first) model as env
`MODEL_ID` and the full list as env `ALLOWED_MODEL_IDS` (comma-separated) unless
you set them yourself. An agent that switches models at runtime should pick from
`ALLOWED_MODEL_IDS`.

## Per-user policy — carrying the principal token to the Gateway

When a workspace governs Gateway tools per user (the policy interceptor is on), the hub
sends every invocation a short-lived principal token naming who the agent acts for, at
`payload["launchpad"]["principal"]` (5-minute lifetime for BYOC). Platform-rendered agents
forward it automatically; BYOC code does it with
[`launchpad_policy_principal.py`](launchpad_policy_principal.py), a dependency-free helper
(copy it next to your entry point):

```python
from launchpad_policy_principal import launchpad_principal_body, launchpad_principal_scope

@app.entrypoint
def invoke(payload, context):
    with launchpad_principal_scope(payload):  # this invocation's token, cleared when it ends
        ...
# before signing each Gateway MCP request body (tools/call, tools/list):
body = launchpad_principal_body(body)         # adds params._meta["launchpad/principal"]
```

An async-generator entry point wraps its events instead:
`async for event in launchpad_principal_turn(payload, my_events(payload)): yield event`.
The token belongs to one invocation only: it is set when the invocation starts and cleared
when it ends (also on an error), and an invocation without a token clears any earlier one.
The helper takes the token OUT of `payload` when the invocation starts, so the rest of your
code — and anything that logs or stores the payload — does not see it: treat it as a
credential, and do not read it from the payload yourself.

With an httpx SigV4 auth flow, sign `_launchpad_with_principal(request)` instead (on
tools/call and tools/list it also adds the `x-amzn-bedrock-agentcore-policy-session-id`
header; any other request is signed unchanged). Without the token, calls whose
policies name a user are denied. The token is a bearer credential: never log it, never put it
into the model input or memory. Run tool calls one at a time (the policy engine records them
in order).

### Checking the samples without AWS

```bash
bash samples/byoc/check.sh        # py_compile both entry points + hermetic pytest
```

`samples/byoc/tests/` fakes `bedrock_agentcore` and the one HTTP call before
loading each `main.py` and asserts the whole path above (descriptor → token →
`GetResourceApiKey` on the descriptor's provider → `POST …/chat/completions` on
the descriptor's endpoint with the endpoint's model name), the echo fallback and
the once-per-process cache.

## hello-http — artifact kind `code_zip`

Python source + `requirements.txt`; Launchpad resolves the requirements for
linux/aarch64 at deploy time and runs the zip on the managed Python runtime.

**requirements.txt guidance.** List direct index dependencies only; version
pins are optional — Launchpad compiles the file into a hashed lock
(`requirements.lock`, shipped in the artifact), which is what makes the build
reproducible. The pip file format is honoured (continuations, comments,
environment markers), but `--hash=` options are dropped: the platform re-locks
against its own deploy target — linux/aarch64, `manylinux_2_28` by default (the
runtime is Amazon Linux 2023 / glibc 2.34; the docs'
`manylinux2014` remains the conservative fallback via
`LAUNCHPAD_RUNTIME_PYTHON_PLATFORM`) — and generates fresh hashes. Refused, so
the file cannot reach outside the platform's package index: `-r`/`-c` includes,
editable installs, local paths, direct URL/VCS entries, and
`--index-url`/`--extra-index-url`/`--find-links`. Source builds never run: a
dependency with no compatible aarch64 wheel fails with the package named — pin
a release that ships one, switch to the `container_source` path, or vendor the
packages in the zip and set `install_requirements=false`. The upload response
(`detected.requirements`) reports the resolve verdict before you deploy.

```bash
cd samples/byoc/hello-http
zip -r ../hello-http.zip . -x '__pycache__/*'   # zip the directory CONTENTS
# — or zip the directory itself; Launchpad normalizes a single top-level dir:
cd samples/byoc && zip -r hello-http.zip hello-http/ -x '*/__pycache__/*'
```

Upload the zip in **Create → Bring Your Own Code → Code zip** (entrypoint
`main.py`), or via the API — see `docs/api.md` (`POST /api/agents/uploads`).

## hello-container — artifact kind `container_source`

The same agent with a `Dockerfile`; Launchpad builds it ARM64 on CodeBuild,
pushes to ECR and deploys the image.

```bash
cd samples/byoc
zip -r hello-container.zip hello-container/
```

Upload in **Create → Bring Your Own Code → Dockerfile build**.

## artifact kind `container_image`

No sample needed — push any image satisfying the contract to a private ECR
repository in the workspace account/region and paste its URI
(`<account>.dkr.ecr.<region>.amazonaws.com.cn/<repo>:<tag>` in the `aws-cn`
partition). The image's code must follow the same model-credential contract as
above to reach a model.
