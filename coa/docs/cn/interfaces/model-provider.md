# Interface: model provider

Every model call of the Python services goes to one OpenAI-compatible model gateway (LiteLLM). There is no other model path and no provider switch: upstream's direct Amazon Bedrock path and Bedrock Guardrails are not part of this build, and nothing screens content. This interface creates no CDK resource.

## 1. One model path, no switch

| Variable or key | Status |
|---|---|
| `COA_LLM_PROVIDER` | Not read by any service; the stacks do not set it. A value left on a unit changes nothing |
| `COA_GUARDRAILS_ENABLED`, `COA_CONTENT_SCREENER` | Not read; the stacks do not set them. There is no content screening (§6) |
| `agentcoreMemoryEnabled` | no such key: there is no session memory code (serve reads no `MEMORY_ID`). A playground session's turns come from the query trace history, `query-trace-history.md` §12 |

Rules the code enforces:

- **An unconfigured gateway is refused, with the place to configure it.** Without `COA_LLM_BASE_URL` or `COA_LLM_API_KEY_SECRET_ARN` (§2) a service raises `LLMConfigurationError: the model gateway is not configured: …`; the message names the variable and the CDK context keys the deployment sets it from (`llm_base_url` / `SCL_LLM_BASE_URL`, `llm_api_key_secret_arn` / `SCL_LLM_API_KEY_SECRET_ARN`). Nothing falls back to another provider or to a default address. Where it happens: serve when it builds its model client (initialisation fails, every request answers 500 `Initialization failed`, the reason is in the log); the ontology engine at import of its app; kg-build before it reads any document; the enrichment task and metric-service at their first model call at the latest.
- **There is no built-in model name.** Every name reaches the code through the variables of §3; a call without one is refused (§4).
- There is no batch inference: kg-build extracts in real time. The run-time code has no batch mode and reads no variable that turns one on. The API still accepts `extractionConfig.useBatchInference`; it has no effect.

## 2. OpenAI-compatible endpoint settings

Read by `coa_common.llm` in every service. The first two are always required.

| Variable | Meaning | Default |
|---|---|---|
| `COA_LLM_BASE_URL` | Endpoint root including the version segment, e.g. `https://<gateway-host>/v1`. `http(s)://` required | none (required) |
| `COA_LLM_API_KEY_SECRET_ARN` | Secrets Manager secret holding the bearer key: ARN or name | none (required) |
| `COA_LLM_SECRET_REGION` | Region of that secret | the task's region (`AWS_REGION`) |
| `COA_LLM_CONNECT_TIMEOUT_S` | TCP/TLS connect timeout | `10` |
| `COA_LLM_STREAM_IDLE_TIMEOUT_S` | Longest silence between two bytes of a chat response. Keep below the gateway's origin read timeout (120 s) | `110` |
| `COA_LLM_MAX_RETRIES` | Retries after the first attempt (429, 5xx, 408/409/425, connection errors, an error event inside the stream, a stream cut without `finish_reason`). An idle time-out is retried once at most, whatever this says. No retry starts that the call's deadline cannot hold | `4` |
| `COA_LLM_MAX_BACKOFF_S` | Cap of one backoff sleep (exponential from 0.5 s, jittered; `Retry-After` honoured up to 60 s) | `20` |
| `COA_LLM_REASONING_HEADROOM_TOKENS` | Added to every caller's `max_tokens`, because the gateway's models spend output tokens on reasoning | `4096` |
| `COA_LLM_MAX_OUTPUT_TOKENS` | Upper bound of the `max_tokens` sent; `0` = no bound. Set it if a model rejects large values | `0` |
| `COA_LLM_EMPTY_RETRIES` | Extra attempts, each with a doubled budget, when a response has no visible answer | `1` |
| `COA_LLM_REASONING_EFFORT` | `reasoning_effort` sent on every chat request; empty sends none | empty |
| `COA_LLM_EMBED_BATCH_SIZE` | Texts per `/embeddings` request | `16` |
| `COA_LLM_EMBED_MAX_INPUT_CHARS` | Per-text character cap before embedding | `8000` |
| `COA_LLM_EMBED_TIMEOUT_S` | Read timeout of one `/embeddings` request. Keep below 120 | `100` |

The stacks inject only the first two. The rest are tuning knobs for a real deployment.

### Secret format

`SecretString`, either the bare key or a JSON object with the key in `api_key` (also accepted: `apiKey`, `key`):

```json
{"api_key": "<the gateway key>"}
```

The value is read with `GetSecretValue` on first use, cached in process memory, re-read once after an HTTP 401 (key rotation), never logged, never written to disk and never placed in an environment variable. The secret is created by the operator in the deployment's account; the stacks are passed its ARN or name. Binary secrets are not supported.

## 3. Variables per compute unit

Model names are in the variables the stacks already set. Their names say `BEDROCK_`: they are upstream's. Their values are the gateway's model names, passed through verbatim (dots, colons and a `global.` prefix are fine; nothing parses a geo prefix).

| Compute unit | Model variables | Also needed | Notes |
|---|---|---|---|
| Serve AgentCore runtime | `BEDROCK_MODEL_ID` (query model, required), `BEDROCK_EMBED_MODEL_ID` (required), optional `GRAPHRAG_LLM_MODEL`, `ALLOWED_OVERRIDE_MODELS`, `BEDROCK_READ_TIMEOUT` (120; wall-clock budget of one call) | §2, `BEDROCK_EMBED_DIMENSIONS` (default 1024) | `MEMORY_ID` must not be set (no AgentCore Memory). `BEDROCK_REGION` must still resolve to the deployment region: serve passes it to DynamoDB, Athena and other clients |
| Ontology ECS task | `LLM_MODEL_ID`, `DESCRIPTION_LLM_MODEL_ID`, `BEDROCK_CHAT_MODEL_ID`, `GROUNDING_LLM_MODEL_ID`, `BEDROCK_EMBED_MODEL_ID`, `BEDROCK_EMBED_DIMENSIONS`, `OSS_DIMENSIONS` | §2 | |
| Sources DB-enrichment ECS task | `BEDROCK_CHAT_MODEL_ID` (required) | §2 | |
| Sources kg-build ECS task | `BEDROCK_CHAT_MODEL_ID` (extraction model, required), `BEDROCK_EMBED_MODEL_ID`, `BEDROCK_EMBED_DIMENSIONS` | §2 | |
| Doc-ingestion trigger Lambda | none | nothing | It makes no model call |
| Metric-service Lambdas (API, import worker) | `BEDROCK_EMBED_MODEL_ID` or `BEDROCK_MODEL_ID` (embedding model) | §2, `BEDROCK_EMBED_DIMENSIONS` (default 1024) | |

### The vector dimension: one rule

**The configuration key is `bedrockEmbedDimensions`** (SSM deployment config, default 1024) and **its run-time variable is `BEDROCK_EMBED_DIMENSIONS`.** `OSS_DIMENSIONS` is a per-module variable, honoured second.

The rule, implemented once in `coa_common.embeddings.resolve_embed_dimensions()`:

1. `BEDROCK_EMBED_DIMENSIONS` if it is set;
2. otherwise `OSS_DIMENSIONS` if it is set;
3. otherwise 1024.

A variable that is set must hold a positive integer (surrounding blanks are ignored). An empty or blank value, text, a decimal, zero or a negative number **raises `ValueError`** naming the variable; it is never replaced by the next source or by the default. The first variable that is set decides; the second is then not looked at.

- Every production reader goes through that function: serve (its model client, GraphRAG configuration), kg-build (`graph_build.py`), the ontology engine (`main.py`, `catalog/ingest.py`), metric-service (`coa_metrics/opensearch_client.py`), and every index mapping through `coa_common.vector_store.index_dimensions()`, which is a call to it. A repository test (`tests/unit/test_embed_dimension_single_reader.py`) fails if production code reads either variable directly.
- So an embedder and the index it writes to resolve the same number from one environment, whichever of the two variables a stack sets.
- Where a bad value surfaces: at import for the ontology engine, kg-build and the metric-service Lambdas (the task or the Lambda fails to start, the message names the variable); at initialisation for serve.
- The stacks set `BEDROCK_EMBED_DIMENSIONS` on the serve runtime, the metric-service Lambdas, the ontology task and kg-build; the ontology task also gets `OSS_DIMENSIONS`, with the same value.
- Use **1024**. The embedder requests that dimension, checks every returned vector against it and raises on a mismatch, so a wrong value fails loudly instead of writing vectors an index cannot hold.
- Not covered by this rule: the literal 1024 in the namespace-deletion client (`coa_control_plane/namespace/cleanup.py`, delete path only). With any dimension other than 1024 it needs the same value by hand.

## 4. Role → model mapping

These model names go into the deployment configuration (SSM `/{prefix}/config`, written at deployment; the synth makes no AWS call), while the gateway's address and the ARN of its key secret are not part of it: they are the CDK context keys `llm_base_url` and `llm_api_key_secret_arn` (`SCL_LLM_BASE_URL`, `SCL_LLM_API_KEY_SECRET_ARN`), required at an account-bound synth; the stacks already carry each key to the variables in the last column. No model name is hard-coded in the Python code: every name reaches it through these variables.

| Role | SSM config key | Value | Variable(s) the stacks set from it |
|---|---|---|---|
| Query: NL→SQL, NL→SPARQL, synthesis, planning, agentic SQL, GraphRAG keywords | `bedrockLlmModelId` | `global.openai.gpt-6.2-sol` | serve `BEDROCK_MODEL_ID` |
| Ontology induction, descriptions, bridge definitions | `bedrockInductionLlmModelId` | `global.openai.gpt-6.2-sol` | ontology `LLM_MODEL_ID`, `DESCRIPTION_LLM_MODEL_ID` |
| Enrichment, document extraction, SHACL inference | `bedrockChatModelId` | `global.openai.gpt-6-luna` | `BEDROCK_CHAT_MODEL_ID` (sources enrichment, kg-build, ontology) |
| Grounding rerank | `bedrockGroundingLlmModelId` | `global.openai.gpt-6-luna` | ontology `GROUNDING_LLM_MODEL_ID` |
| Embeddings | `bedrockEmbedModelId` | `amazon.titan-embed-text-v2:0` | `BEDROCK_EMBED_MODEL_ID` (serve, ontology, kg-build), metric-service `BEDROCK_MODEL_ID` |
| Embedding dimension | `bedrockEmbedDimensions` | `1024` | `BEDROCK_EMBED_DIMENSIONS` (and the alias `OSS_DIMENSIONS` on the ontology task) |

Why these values: each role takes the OpenAI model of the tier that corresponds to the
Claude model stock v0.3.11 uses for it. Stock uses Claude Sonnet 5 for the query and induction roles and Claude Haiku 4.5
for enrichment, extraction and grounding rerank (the upstream defaults in `libs/ts-shared`). On Amazon Bedrock the OpenAI line names its
tiers Sol (complex coding and agentic work), Terra (balanced) and Luna (high-volume extraction, summarization,
classification, routing), as the "OpenAI" model cards in the AWS documentation describe them. So Sonnet 5 -> the Sol tier and
Haiku 4.5 -> the Luna tier. Within each tier the newest generation on Bedrock is used:
GPT-6.2 Sol and GPT-6 Luna (Sol generations on Bedrock: 5.6, 6, 6.1, 6.2; Luna: 5.6, 6). The embedding model is not a Claude model in stock (Cohere Embed v4) and stays Titan V2.
The gateway must offer every name in this table.

As JSON for the SSM parameter:

```json
{
  "bedrockLlmModelId": "global.openai.gpt-6.2-sol",
  "bedrockInductionLlmModelId": "global.openai.gpt-6.2-sol",
  "bedrockChatModelId": "global.openai.gpt-6-luna",
  "bedrockGroundingLlmModelId": "global.openai.gpt-6-luna",
  "bedrockEmbedModelId": "amazon.titan-embed-text-v2:0",
  "bedrockEmbedDimensions": 1024
}
```

For the mapping to reach every unit the stacks also pass `BEDROCK_EMBED_DIMENSIONS` to the serve runtime and the metric-service Lambdas. kg-build reads `BEDROCK_CHAT_MODEL_ID`; the trigger Lambda has no model variable.

The Python code has no fallback for these variables, so every variable above must be set. A model call without a model name raises `LLMConfigurationError` ("no model name was given for this call, and there is no built-in one …") before any request is sent. In a synth made without the deployment configuration the stacks put the placeholder `model-name-not-configured` into these variables, and `bin/app.ts` blocks the deployment of a stack that carries it.

## 5. IAM

Each role in §3 needs:

```json
{
  "Effect": "Allow",
  "Action": "secretsmanager:GetSecretValue",
  "Resource": "<ARN of the gateway key secret>"
}
```

plus `kms:Decrypt` on the key if the secret uses a customer-managed KMS key. Roles: serve runtime role, ontology task role, DB-enrichment task role, kg-build task role, and both metric-service Lambda roles.

A role that cannot read the secret fails closed: no request is sent, the error is `LLMConfigurationError: cannot read the API key secret '<id>' in <region>: AccessDeniedException`, and the failure is remembered for 30 s so a job does not repeat the denied call for every model call.

Nothing Bedrock is called, and no role the stacks create is granted any of these:

- `bedrock:InvokeModel`, `InvokeModelWithResponseStream`, `Converse`, `ConverseStream` on `inference-profile/*`, `foundation-model/*` (serve, ontology, enrichment, kg-build, metric-service).
- `bedrock:ApplyGuardrail` and the `guardrail/*` resources; `ssm:GetParameter` on `<prefix>/bedrock/*guardrail*`.
- `bedrock:CreateModelInvocationJob`, `GetModelInvocationJob`, `ListModelInvocationJobs`, `StopModelInvocationJob`, and `iam:PassRole` to the batch role (kg-build).
- `aws-marketplace:ViewSubscriptions`, `Subscribe` (ontology).

Network: outbound HTTPS 443 from the private subnets (and from the AgentCore runtime in VPC mode) to the gateway host through NAT; the Secrets Manager interface endpoint already exists. No Bedrock endpoint is contacted.

## 6. Bedrock-side CDK resources

| Resource | Where upstream has it | In the stacks |
|---|---|---|
| `bedrock-runtime` interface VPC endpoint | `network-stack.ts` | not created |
| Batch-inference role (trusts `bedrock.amazonaws.com`), `BATCH_INFERENCE_ROLE_ARN`, the state machine's `USE_BATCH_INFERENCE` override | `sources-stack.ts` | absent |
| The guardrail stack (two guardrails, four SSM parameters) and every consumer of those parameters | `guardrail-stack.ts`, `sources-stack.ts`, `ontology-stack.ts`, `app.ts` | not created, not set; no run-time code reads them |
| IAM grants on Bedrock model ARNs; the trigger Lambda's model-ARN variable and the state machine's container override of it | `metric-service-stack.ts`, `sources-stack.ts` | not granted; no such variable, no override |
| `cloudwatch:PutMetricData` on the `<prefix>-<env>/Guardrails` namespace | `sources-stack.ts`, `ontology-stack.ts` | not granted: nothing writes that namespace |
| Dashboard widgets on the `AWS/Bedrock` namespace keyed by `ModelId` (latency, errors, tokens, cost expressions) | `ontology-stack.ts`, `sources-stack.ts` | created; they stay empty, nothing fails |
| AgentCore Memory resource, `MEMORY_ID`, its grants | `serve-stack.ts` | not created, not set; serve has no code that uses them |

Application metrics keep working (`<prefix>-<env>/Ontology`, `<prefix>-<env>/Embeddings`, enrichment token metrics). Cost figures do not: `bedrock_metrics.cost_for` prices by Bedrock model id and returns 0.0 for a gateway model name (one `bedrock_metrics_unknown_model_id` warning per call), and enrichment prices at Haiku rates. Token counts are correct.

### No content screening

Nothing in COA screens a question, a retrieved chunk, a document or an answer. Upstream applies Bedrock Guardrails, which only Bedrock can apply, and this build calls no Bedrock model. What follows from that:

- No PII masking, prompt-attack screening, content filtering or document quarantine takes place. No log line, metric or trace step reports screening as skipped either: there is nothing to skip.
- The trace has no `t3.guardrail` step and no `guardrail_blocked` status, and the invoke response has no `guardrailBlocked` field. The trace list refuses `status=guardrail_blocked` like any unknown status.
- Two checks upstream has for the guardrail's PII placeholders are absent: the NL→SQL refusal `guardrail_masked_literal`, and the agentic retriever's filter for named terms of the form `{NAME}`. Text of that form is ordinary text.
- The `Synthesizer` starts without a guardrail id.
- Protections that are not content screening stay: the SQL firewall, authorization, the input length limits.
- If the gateway itself filters (a guardrail configured inside LiteLLM), COA sees only the gateway's answer: a refusal arrives as an HTTP error or as `finish_reason: content_filter`, which COA reports as a model-side filter.
- A deployment that needs content screening has to add it as new work. There is no extension point.
## 7. What the gateway must sustain

Timeouts. Every chat call is streamed, so the limit that matters at the gateway is silence between bytes (120 s origin read timeout), not call duration. The durations below are the wall-clock deadlines the clients apply.

| Call | Deadline | Model role |
|---|---|---|
| Serve query calls, GraphRAG keywords | 120 s (`BEDROCK_READ_TIMEOUT`); streamed synthesis up to 300 s | query |
| Ontology descriptions, RIGOR, grounding rerank | 120 s | induction / grounding |
| Bridge definitions | 900 s | induction |
| Table and column enrichment | 180 s (`ENRICHMENT_TABLE_TIMEOUT_SEC`) | chat |
| Document extraction | 300 s (`EXTRACTION_TIMEOUT_SECONDS`) | chat |
| Embeddings (not streamed) | 100 s per request of up to 16 texts | embedding |

Concurrency per running job (jobs overlap, and a gateway may be shared):

| Source | Parallel requests |
|---|---|
| Grounding rerank | up to 32 chat |
| Document extraction | 16 chat per kg-build task (4 processes × 4 threads) |
| Enrichment | 10 chat per scan |
| Embeddings | 10 requests per embedder, each up to 16 texts |
| Serve | up to 10 model calls per runtime process |

Largest request: `max_tokens` 16,384 + 4,096 headroom = 20,480 (enrichment, extraction); prompts up to 200,000 characters (enrichment input cap).

### Failures an operator will see, and what to do

Provider errors carry the HTTP status, the provider's request id when it sent one, and at most 300 characters of the provider's message with credentials removed (the configured key value, `Bearer …`, `Authorization`/`api_key` fields, `sk-…` tokens). A 401 or 403 quotes nothing from the body. The request is never included.

| Error (`coa_common.llm`) | Meaning | Retried | What to do |
|---|---|---|---|
| `LLMIdleTimeoutError` — "no byte from model X for 110 s (idle time-out)" | The stream went silent for `COA_LLM_STREAM_IDLE_TIMEOUT_S`: almost always the model reasoning for longer than the gateway (120 s) keeps a silent connection open | Once, and only if the time left before the caller's deadline is at least as long as the attempt that failed | Make the work per call smaller (fewer columns per enrichment batch, smaller chunks), lower the output budget, set `COA_LLM_REASONING_EFFORT=low`, or map the role to a faster model. Raising the CDN origin read timeout (and then `COA_LLM_STREAM_IDLE_TIMEOUT_S`, kept below it) is the last resort |
| `LLMIncompleteStreamError` — "ended without a finish_reason" | The stream ended cleanly but the model never said it had finished: a proxy cut it | Yes, while no text was handed to a consumer | If frequent, look at the gateway and CDN logs for that request id |
| `LLMEmptyResponseError` — "no visible answer" | The model spent its budget reasoning (`finish_reason=length`) or produced nothing | Once, with a doubled budget (`COA_LLM_EMPTY_RETRIES`) | Raise `COA_LLM_REASONING_HEADROOM_TOKENS`, lower the reasoning effort, or use another model |
| `LLMProviderError` 429 / 5xx | Rate limit or upstream failure | Up to `COA_LLM_MAX_RETRIES`, honouring `Retry-After`, never past the deadline | Check the gateway's limits against §7's concurrency |
| `LLMProviderError` 400 / 404 | The request is wrong for this model (unknown model name, unsupported field or value) | No (a 400 naming `temperature` or `reasoning_effort` drops that field once) | Fix the model name or setting; the message says which |
| `LLMProviderError` 401 | The key was rejected | Once, after re-reading the secret | Check the secret's value |
| `LLMConfigurationError` | Missing endpoint or secret, unreadable secret, a call without a model name | No | Fix the configuration named in the message |

Retries do not multiply. The HTTP client is the only layer that retries a request; the callers above it (enrichment, grounding, bridge, extraction, GraphRAG) do not re-send the same request, and the embedder re-sends a failed batch as sub-batches only for an input-size complaint or one split after a time-out. On the Strands path the OpenAI SDK is limited to one retry, and Strands itself retries a throttled turn with its own backoff inside the agent's deadline.

Extraction sends no `temperature`, so document extraction runs at the model's default sampling temperature (upstream's Bedrock path sends 0.0). Reason: which gateway models accept the field is not known, and a rejected request would cost one failed call per worker process. If a real deployment shows the chat model accepts `temperature: 0`, sending it is a one-line change in `_openai_compatible_extraction_llm` (`temperature=0.0`); until then expect slightly less reproducible extraction.

## 8. Checklist for the real gateway

Run from a host or task inside the deployment VPC, with the project's own secret. Record results in the deployment log.

1. [ ] `GET {base}/models` with the key returns 200 and lists every model named in the role mapping.
2. [ ] Secret readable by each role in §5 (`GetSecretValue`), and the value has one of the accepted formats.
3. [ ] Streaming chat on each chat model: `stream: true`, `stream_options: {"include_usage": true}` returns `data:` chunks, a final usage chunk and `data: [DONE]`; `Content-Type: text/event-stream`; no buffering by the CDN (first byte within a few seconds).
4. [ ] During a long reasoning phase bytes keep arriving (reasoning deltas or keep-alives): one call with a large prompt on each chat model shows no silence longer than 110 s. If a model thinks silently for longer, lower its budget, set `COA_LLM_REASONING_EFFORT=low`, or raise the CDN origin read timeout.
5. [ ] `max_tokens: 20480` is accepted by every chat model of the table above (measured through a gateway for `global.openai.gpt-6.2-sol` and `global.openai.gpt-6-luna`). If not, set `COA_LLM_MAX_OUTPUT_TOKENS` to the model's limit.
6. [ ] `temperature: 0` is accepted or rejected with a 400 that names `temperature` (the client then drops it for that model). Same for `reasoning_effort` if it is used.
7. [ ] Reasoning text arrives in `delta.reasoning_content` / `delta.reasoning`, or as a leading `<think>` block, and not mixed into `content` in another form.
8. [ ] Tool calling on the query model, streamed: `tools` accepted, `delta.tool_calls` returned with JSON arguments, and a second turn with `assistant.tool_calls` + `tool` messages accepted (agentic NL→SQL uses 4–5 tools).
9. [ ] Embeddings: `amazon.titan-embed-text-v2:0`, `input` of 16 texts, `dimensions: 1024`, `encoding_format: "float"` → 16 vectors of 1024 floats, `index` present, norm 1.0. An 8,000-character Chinese text embeds (otherwise lower `COA_LLM_EMBED_MAX_INPUT_CHARS`; the client also halves a rejected text twice before failing).
10. [ ] 429 and 5xx come back with a status code (and ideally `Retry-After`), not as a hung connection.
11. [ ] Load: 32 parallel short chat calls on the grounding model and 16 parallel long ones on the chat model complete without 429 storms; note the gateway's rate limits.
12. [ ] From an AgentCore runtime in VPC mode: the serve health check (`embed`) succeeds, proving the NAT route and the secret read.
13. [ ] After a database scan: tables and columns have descriptions (acceptance item 4); the log shows no model client error.
14. [ ] After a document ingestion: the kg-build log shows `extraction_llm_openai_compatible`, no `ModelError: Invalid LLM type`, and chunks and topics are indexed. This run is what exercises graphrag-toolkit with a non-Bedrock LLM.
15. [ ] A Tier-3 lexical query returns results and its usage is reported complete.
16. [ ] Wrong key: `curl -s -H "Authorization: Bearer wrong-key-1234" {base}/models` — note whether the 401 body echoes the key or part of it. The client quotes nothing from a 401/403 body and redacts credentials elsewhere, so this is a check on the gateway.
17. [ ] One ontology induction on a small source: descriptions generated, grounding rerank fan-out (up to 32 parallel calls) without 429 storms, and at least one bridge-definition call; no `LLMIdleTimeoutError` in the log, or note which model and call produced it.
18. [ ] One agentic NL→SQL query through serve (deep-reasoning strategy): the Strands agent calls its tools and returns SQL that executed; `agentic_token_usage` is logged.
19. [ ] The refusal behaves as documented: with `COA_LLM_BASE_URL` unset on one task, the log shows the `LLMConfigurationError` of §1 and no model call is made.

## 9. Code map

| Piece | Location |
|---|---|
| Settings; the "gateway is not configured" refusal | `libs/common/src/coa_common/llm/settings.py` |
| Secret loader | `libs/common/src/coa_common/llm/secrets.py` |
| HTTP client (chat streaming, embeddings, retries; the "no model name" refusal) | `libs/common/src/coa_common/llm/openai_client.py` |
| Chat client (enrichment, SHACL) | `libs/common/src/coa_common/llm/chat.py` |
| Embedder | `libs/common/src/coa_common/llm/embeddings.py`; `resolve_embed_dimensions()` and the LlamaIndex adapter in `coa_common/embeddings.py` |
| LlamaIndex LLM (graphrag) | `libs/common/src/coa_common/llm/llama_index_llm.py` |
| Strands model builder | `libs/common/src/coa_common/llm/strands_model.py` |
| Serve `LLMClient` | `packages/context-manager/src/coa_serve/clients/openai_compat.py` |
| Error types; redaction of provider text | `libs/common/src/coa_common/llm/errors.py`, `redact.py` |
| Result and error types shared by the callers; they keep their upstream names (`BedrockInvocationResult`, `BedrockTruncationError`, `InputTooLargeError`) | `libs/common/src/coa_common/bedrock.py` |
| Local fake of the API for tests | `libs/llm-testing/` (workspace member `coa-llm-testing`, development only; no image or Lambda bundle installs it) |
