# Interface: observability (spans source, Chat trace rail)

The Observability module is
`backend/app/services/observability.py` (Logs Insights aggregations, 60 s cache,
`run_insights_queries`, `_spans_source()`) with `backend/app/routers/observability.py`
(`/api/observability/*`); the session trace rail is `backend/app/services/traces.py`.
Contract for the module's AWS surface and for the CN-specific rules it must follow.

## Spans source

Every Logs Insights query starts from `_spans_source()`: `SOURCE logGroups(namePrefix:
['aws/spans', '/aws/bedrock-agentcore/runtimes/'])`, narrowed by
`Settings.observability_spans_source` (`both` | `spans` | `runtime_logs`). Per-agent
runtime groups hold application logs and OTEL log records mixed with spans, so a span
reader must filter for real spans (`ispresent(name) or ispresent(spanName)`), never on a
session-id substring alone. Ids are interpolated into query literals and are validated
by `SESSION_ID_RE` / `TRACE_ID_RE` first (router and service, defense in depth).

## Tokens only — no USD estimates

Dashboard tiles / `tokens_by_model`, trace rows, span rows, trace meta, session rows and
the session summary carry **token counts only** (`tokens.{input,output,total}` plus
`cache_read` / `cache_write` where the span reports them). No response carries a cost
estimate, and the backend keeps no price table.

## Malformed rows in a trace

`GET /api/observability/traces/{trace_id}` builds the waterfall from the `@message` rows of
one Logs Insights query. A row that is not an OTEL span object (a plain-text log line, a
JSON array / string / number / `null`, or a span whose `attributes` / `status` / `resource`
is not an object — a correlated log record, a truncated export) is never a 500: it is
skipped or rendered with empty fields, and **never silently**: `meta.malformed =
{rows, attrs, status, resource}` counts every skipped row and coerced field (all `0` for a
clean export), and the service logs ONE `WARNING` per trace naming the shapes
(`launchpad.observability`: `trace <id>: malformed span rows … rows=1, attrs=2`) — shapes
only, never row content. A non-zero count means the waterfall shows fewer or barer spans
than the trace had; the console may surface it as a notice. Pinned by
`backend/tests/property/test_trace_properties.py::test_a_malformed_span_row_never_turns_the_trace_detail_into_a_500`
(ten row shapes, the count per shape and the single warning).

## Credential attributes are masked

ADOT's botocore instrumentation (`aws-opentelemetry-distro`, `patches/_botocore_patches.py`)
records the caller's STS access-key id as `aws.auth.account.access_key` on every AWS SDK
span a runtime emits; the attribute is unconditional (no OTEL setting turns it off). The
read side masks it: one helper, `backend/app/services/strands_eval/redaction.py`, replaces
the value of any key matching `access_key` / `secret` / `session_token` / `authorization` /
`x-amz-security-token` / `password` (case-insensitive, any nesting level) with
`[redacted]` — the key stays, so an operator sees that something was removed — and masks
any `A(S|K)IA[A-Z0-9]{16}` access-key id inside string values. Applied at:

- `observability.build_span_tree` — every span's `attributes` in
  `GET /api/observability/traces/{trace_id}` (console 可观测 → trace → 原始属性), masked
  before the trace cache. The trace/session list views, the session detail and the Chat
  trace rail return no raw attributes.
- `LaunchpadSpansProvider._run_logs_insights_query` — every record the evaluation engine
  maps into a strands `Session` (judge prompts, detectors, recommendation trajectories),
  on the backend and in the evaluation worker zip, which ships `redaction.py`.
- `evaluation/log_streams._snippet` — the evaluation-task log-stream keyword excerpt,
  masked before the excerpt is cut.

Recommendation tool evidence and from-sessions datasets read named fields only (tool
name / call id / status / description, transcript turns), never the attribute bag. Spans
already in CloudWatch keep the raw value; the CloudWatch console is outside the platform.
Pinned by `backend/tests/test_span_redaction.py`,
`tests/test_observability.py::test_trace_detail_masks_credential_attributes`,
`tests/evaluation/test_spans_provider.py::test_records_reach_the_mapper_with_credentials_masked`
and `tests/evaluation/test_log_streams.py::test_snippet_masks_access_key_ids_before_the_cut`.

## Session transcript sources (`observability.session_transcript`)

The session detail (`GET /api/observability/sessions/{id}`), the evaluation result drawer
(`.../transcript`) and the trajectory picker (`POST /session-previews`) share one reader.
It tries these sources in order:

1. **A chat ledger row** (console chat): Memory events under the agent-scoped actor,
   reconciled against `chat_messages`. `source: "chat"`.
2. **An evaluation run that replayed the session** (`replay_run_of`): the session id is a
   key of a run's `scenario_map`, i.e. a dataset scenario's pre-assigned session. The run
   names the agent it drove (over any `agent_id` the caller passed) and supplies the
   content-log start (its `created_at`) when the caller sent no `since`. Memory is read
   first, then that agent's runtime content records (`eval_turns_from_content_logs`). These
   are the same records the run's `extraction_check` compares, so a memory-disabled agent's
   replay still shows exactly what was asked and answered. The answer is never rebuilt from
   the dataset's `expected_response`. `source: "eval"`, `run_id` = the run. A session that is
   only listed in a run's `session_ids` (a run over existing sessions) is not claimed this
   way. A scenario retried under the same session id shows every attempt's
   turns, because each was really sent.
3. **Anything else** (`/v1`, direct invokes): Memory probes, then the content logs when the
   caller gave the agent and the start. `source: "external"`. With nothing found:
   `{available: false, reason: "not_platform_session"}`.

Visibility: a replayed session is read like a conversation of the person who started
the replay. That person and an administrator read it, in a shared workspace as in an
isolated one. Anybody else gets the transcript route's
`404 observability.session_not_found`, even on an agent they do see. The rule is the one
every conversation read asks (`services/session_visibility.py`; the hub records each
replayed session with its initiator in `replay_sessions`). Inside the reader, the run
supplies the agent and the start only to a viewer who may read that run
(`evaluation/eval_access.py`). The run's agent is in the payload, so a hidden agent is the
same 404. Pinned by `tests/test_observability.py::test_transcript_replay_*` and
`tests/test_agent_visibility.py::test_replay_session_transcript_is_its_initiators`.

## Token counts include the prompt cache

Every token block (trace rows, session rows, a trace's `meta`, a session's `summary`, the
dashboard tile, `tokens_by_model`) is `{input, output, cache_read, cache_write, total}`.
- `input` is the providers' UNCACHED prompt tokens (the provider's `inputTokens`).
- `total` = input + output + cache read + cache write. That is what the provider's own
  `total_tokens` adds up to (Kimi K3 and GLM-5.3 span records, with and without cache writes).

Where the cache counts live. Strands emits each model call twice:
- the terminal provider span (`gen_ai.system` names the provider) carries input / output only;
- its wrapper chat span (`gen_ai.system=strands-agents`) adds `cache_read_input_tokens`,
  `cache_write_input_tokens` and `total_tokens`.

The aggregates count the provider span, so a call's tokens are not counted twice. The
provider span carries no cache counts, so:
- the Logs Insights queries (`_IS_LLM_FIELDS`, `q_trace_aggregates`, `q_session_aggregates`)
  also sum the cache counts over the wrapper chat spans
  (`wrapper_cache_read` / `wrapper_cache_write`);
- `_cache_tokens` prefers the provider sums and falls back to the wrapper's, the same rule
  `_llm_usage` applies to input / output;
- the trace detail's span rollup does the same per component.

OpenInference spans (`llm.token_count.*`, native Claude SDK) count the WHOLE prompt in
`prompt`, with `prompt_details.cache_*` as its breakdown, so the uncached `input` is
prompt − cache. This follows the OpenInference semantic conventions. The dashboard's token figures are the sums
of the trace rows it counts (it does not read the CloudWatch token metric).

Console: wherever input is shown (dashboard tile and per-model bars, trace / Traces-page /
session token lines, a span's token block), "input" is the whole prompt
(`v2/judgeTokens.tokenSplit`: input + cache reads + cache writes), with a tooltip that splits
uncached / cache reads / cache writes. This is the same meaning SCORE NOW and the run's judge
line give it. Pinned by
`backend/tests/test_observability_cache_tokens.py` (hand-written spans in the shape
production records) and
`frontend/src/v2/pages/observability/TraceDetail.test.tsx`.

## The dashboard counts the rows of the lists

`GET /api/observability/dashboard?range=&force=` is computed from the rows of the session
and trace lists, which are filtered per caller:

- `services/observability.dashboard_rows` reads the trace list, the session list and the
  tool calls per `(tool, trace)` of the range — four queries in one Logs Insights batch,
  each part stored under the cache key its own list route reads, so opening the dashboard
  and then a list is one read;
- the router keeps the rows the caller's lists show (`_listed_traces`, `_listed_sessions`:
  the ONE filter of the list routes and the dashboard) and `dashboard_of` computes every
  figure from them. A member's dashboard is therefore about what that member may read; an
  administrator's about everything the administrator's lists hold (account- and
  region-level telemetry, as the lists say).

Definitions, printed on the page: a trace is one call of an agent; it is an **error** when
any of its steps reported one — the trace list's status, so a tool call that failed and was
recovered from counts; latency is the trace's duration as the list shows it (nearest-rank
P50 / P95); a tool's success rate is by call; tokens are the trace rows' sums, a trace that
used several models counted under the last one it called; a runtime's own health-check
traces (`is_system_trace`, hidden by default in the trace list) are left out.

The answer adds `scope: {viewer: "member" | "admin", trace_limit, session_limit, truncated,
system_traces}`. `truncated` is true when a list window (500 rows, cut before the
visibility rules) was full — the dashboard and the lists then cover the newest 500 only,
and the page says so.

## Chat trace rail — `GET /api/traces/{session_id}`

The route lives in
`routers/observability.py` as a second router with prefix `/api`, outside
`/api/observability` (the path upstream uses; the frontend's `chatApi.trace()` calls it), and is
`MEMBER` in `core/route_policy.py`. The handler applies the chat-history ownership rule
before any query: the id must be a `chat_sessions` row of the caller's workspace — otherwise 404.
`services.traces.session_trace(session_id, workspace, lookback_hours)` runs ONE Insights
query through the shared source, keeps only JSON rows that are spans, and returns
`{session_id, span_count, spans[{name, category, start_ms, duration_ms, trace_id}],
log_groups, log_group, lookback_hours, cloudwatch_url, log_group_url, unavailable_reason}`.
A query failure is **not** an HTTP error for this side panel: `spans = []` and
`unavailable_reason = <AppError code>`.

## Partition-aware console deep links

The module never writes a console hostname. `WorkspaceContext.console_host`
(`aws_clients.console_host_for_partition`) maps the partition to the Management Console
host — `console.aws.amazon.com` (aws), `console.amazonaws.cn` (aws-cn),
`console.amazonaws-us-gov.com` — because console hosts do **not** follow `dns_suffix`
(`console.amazonaws.com.cn` does not exist). Regional URLs are
`https://{region}.{console_host}/cloudwatch/home?region={region}#…`.

- `traces.insights_url(workspace, session_id, log_groups, lookback_hours)` — Logs Insights
  pre-filled with the rail's own pipeline (editor text), the contributing log groups as
  `source` (fallback `aws/spans`), relative window `lookback_hours × 3600 s`. Encoding is
  the console's own: `?`/`=` as `$3F`/`$3D`; inside `queryDetail` strings every byte
  outside `[A-Za-z0-9._-]` is `*xx`; the structural `~ ( ) '` are double percent-encoded
  with `%` written `$` (`~` → `$257E`).
- `traces.log_group_url(workspace, log_group)` — the group page; `/` is `$252F`.

`tests/test_chat_trace_route.py` pins both hosts and the encoding. `scripts/cn_lint.sh`
flags `console.aws.amazon.com` / `signin.aws.amazon.com` (plain or regex-escaped) too — a console host
matches neither `arn:aws:` nor `.amazonaws.com` — so the table in `aws_clients.py`
is the only place these literals may appear (marked `cn-lint: allow`).

## Frontend

V2: `frontend/src/v2/pages/chat/TracePanel.tsx` (tab `trace` of `Inspector`; the default tab
is `memory`), loaded by `v2/pages/Chat.tsx` when the TRACE tab looks at a session it
has no trace for (opening the tab, restoring a session, the first completed turn) and on
LOAD TRACE; links: OPEN IN OBSERVABILITY (`/v2/observability?tab=sessions&view=session&id=`)
and CloudWatch (`cloudwatch_url` verbatim). Locales: `v2.chat.tabTrace / traceLoad /
traceIdle / traceEmpty / tracePlaceholder / traceMore / traceUnavailable / openInObs /
spanCat.*` and `chatPage.traceTitle / tracePlaceholder / traceLoad / traceEmpty / openInObs`.
