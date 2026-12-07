# Hermetic quality suites — fault injection, the permission matrix, the API contract run

Three parts of the hermetic
backend suite (`backend/tests/`, run by `make verify` through the backend pytest step —
no AWS, no network, temp ledger). They exist so that three questions have a mechanical
answer instead of a reading of the code:

1. **What does the platform do when an upstream fails?** — `tests/faults/`
2. **Who may do what, to which resource, in which visibility mode?** —
   `tests/test_permission_matrix.py`
3. **Does the API answer what its OpenAPI says, for inputs nobody wrote by hand?** —
   `tests/contract/test_openapi_schemathesis.py`

Two more questions are answered in §6: **Can every combination the creation form offers either deploy or be refused at
creation?** — `tests/test_creation_matrix.py`; and **Can a stage refuse an input the request
boundary should have refused?** — `tests/test_fail_early_guard.py`.

## 1. Fault injection — `backend/tests/faults/`

### 1.1 Why fixtures, not ad-hoc stubs

The production code *classifies* exceptions
(`strands_eval/runtime_invoke.is_transient_invoke_error`, `strands_evals.is_throttling_error`)
and decides to replay, wait, record or fail on the exact shape. A test that raises
`RuntimeError("boom")` exercises none of that. The fixtures in `tests/faults/conftest.py`
render one vocabulary of faults into the three shapes the upstreams really produce, and
arm the suite's existing stubbed clients with them.

### 1.2 The vocabulary

| fixture | what it stands for | `frame` rendering (default) | `client` / `transport` rendering |
|---|---|---|---|
| `bedrock_5xx(n, surface=)` | a Bedrock `internalServerException` on the model call  | SDK frame `error_type: EventStreamError`, text names `internalServerException` | `ClientError` code `InternalServerException`, HTTP 500 |
| `throttle(n, surface=)` | the model / Runtime throttling the caller | SDK frame `error_type: ModelThrottledException` (`ThrottlingException` in the text) | `ClientError` code `ThrottlingException`, HTTP 429 |
| `read_timeout(n, surface=)` | a read timeout on the model (Harness side) or on the data-plane socket | SDK frame `error_type: ReadTimeoutError` | botocore `ReadTimeoutError` raised by the call (`surface="transport"`) |
| `sdk_error_frame(error_type, error=None)` | any terminal frame of the AgentCore SDK (`ValidationException`, `ContextWindowOverflowException`, an expired bearer, …) | one frame with that class name | — |
| `worker_replay_5xx(n, *session_ids)` | the eval worker's `InvokeAgentRuntime` answering 5xx on named sessions | — | `FlakyInvoke`: a `WorkerEnv.invoke` whose first `n` calls per session raise, then answer |
| `worker_judge_5xx(n)` / `worker_judge_throttle(n)` | the judge model failing | — | `FlakyJudge`: a scripted strands `Model` whose first `n` model calls raise a 500 / 429 `ClientError` |

Surfaces (`Fault.surface`): **frame** = the SDK's terminal error frame inside an otherwise
healthy stream (`{"error", "error_type", "message"}`, `rt.SdkStreamError`) — the Harness
side failed; **client** = a `ClientError` raised by the call itself — the Runtime answered
before any stream opened; **transport** = botocore's `ReadTimeoutError` on the call.

Injection points:

* `spans_session` — `(provider, session_id)`: a real strands `Session` from
  `tests/fixtures/spans_session.json` through `LaunchpadSpansProvider`, for judge-path tests.
* `HAS_UPSTREAM_TRANSIENT` — the import guard (`rt.is_upstream_transient`). The
  scenarios that only hold once a shared transient classifier lands are `xfail(strict=True)`
  on a **behaviour probe** (`judge_retries(fault)`), never on the
  symbol: they flip to real passes the moment the classifier changes, and a strict xfail
  that starts passing fails the gate until the mark is removed.

### 1.3 Scenarios pinned

`test_worker_faults.py` — the eval worker library (`TRANSIENT_SCENARIO_RETRIES = 2`):

| scenario | contract |
|---|---|
| replay recovers after 1 / 2 × 5xx | `status: ok`, `retries == n`, every attempt on the **same** pre-assigned session id, `on_retry(next_attempt, exc)` announced each |
| replay exhausts the budget | an **errored scenario** (`error_kind: infrastructure`, `attempts == 3`, the `k/N attempts` wording), never a crashed run |
| faults are per session | S2 answers first time while S1 replays |
| judge throttled 1 / 2 × | retried (bounded back-off): one scored record, `n + 1` model calls |
| judge 5xx once | retried: one scored record, 2 model calls (the behaviour probe `judge_retries` would turn it back into a strict xfail if the retry were lost) |
| judge 5xx forever | one error record per evaluator (`ClientError … InternalServerException`), the run goes on |

`test_restart_sweeps.py` — a backend restart mid-work, through the real startup
(`create_app(resume_jobs=True)`): a Chat turn left with its claim
is persisted `interrupted` from its event log and gets a terminal `error` event (a
reattaching client sees the end, the claim is cleared); a Runtime canary loses its
`running_action` flag and carries `… interrupted by a backend restart —
retry the action`; an eval run queued before dispatch is failed honestly (`submit the run
again`), one whose worker job was dispatched is re-attached by its job id and settles
(every dispatched phase; a `FAILED` job settles the row failed with the worker's reason);
a second start sweeps nothing.

### 1.4 Adding a scenario

Arm the stub, drive the real entry point, assert the documented marker:

```python
def test_my_case(client, ready, harness, bedrock_5xx):
    harness.reply("ok")
    harness.inject(bedrock_5xx(1, surface="client"))
    events = _turn(client, _open(client), "q")
    assert [k for k, _ in events][-1] == "done"
```

A new fault kind is one `Fault(...)` factory in `conftest.py` (both renderings) plus a
fixture; a new injection point is a stub subclass that pops `self.faults` per call.

## 2. The permission matrix — `backend/tests/test_permission_matrix.py`

### 2.1 Shape

One table — `EXPECTED` (status per role) and `LISTED` (whether the seeded row appears in a
list) — covers **22 kinds × their operations × 5 roles × 2 visibility modes = 770 cells**
— every one asserted against the running app. A guard
(`test_every_route_that_administers_accounts_is_a_cell_of_the_table`) fails when a live
route under `/api/users` is neither a cell nor listed, with its reason, as outside the
table. The table is the living permission spec;
the code it was derived from is `app/core/route_policy.py` and
`docs/cn/interfaces/users-and-ownership.md` §4 / §7.

| axis | values |
|---|---|
| roles | `anon` (no session → 401 from the auth middleware), `member` (the creator of the seeded row), `member-other` (another approved member), `admin` (a `users` row with role admin), `config-admin` (the `LAUNCHPAD_AUTH_USERNAME` operator — an administrator without a `users` row) |
| kinds | agents, chat sessions, `/v1` access credentials, datasets, evaluators, runs, Runtime canaries, knowledge bases, managed memories, users, applications for an account, workspace visibility setting, videos (manage + the member feed), announcements (manage + the member feed), policies. |
| operations | list, get-by-id, create, update, delete — only the ones a kind has (datasets have no by-id GET; chat sessions no delete; users no get; the visibility setting only get / update) |
| modes | `shared`, `isolated` (`Workspace.settings.resource_visibility`, switched per cell) |

A cell value is one status, or `(shared, isolated)`. Reading guide:

* `HIDDEN = (200, 404)` — visible under `shared`, the kind's own not-found under
  `isolated` (`agent.not_found`, `dataset.not_found`, `memory.not_managed`, …).
* The `member` and `member-other` columns are BUILDERS — approved with every permission
  granted, because the kinds are created and edited by members. What a newly approved
  account holds (a business user: only `identity.grant`) and what it is refused is
  `tests/test_default_member_permissions.py`, which walks every `perm:*` route of the table.
* Agents: create / redeploy / delete ride `perm:agents.*` **and** the
  creator-or-admin gate: a stranger gets `403 agent.forbidden` under `shared`, 404 once
  hidden. `/v1` access credentials and chat sessions follow the member rules of users-and-ownership.md §4 in **both** modes
  (own keys / own sessions listed; a foreign id is 404, never 403); the by-id session stop
  stays open under `shared` (the list is the rule) and is gated under `isolated`.
* Datasets, evaluators, runs, KBs, memories: anyone with a session acts on what they can
  see (`VISIBLE_RW`). Canaries: the same reads; create is a `422` probe and the action a
  `409 stage_not_ready` probe — both prove the gate was passed without touching AWS.
* Users, the visibility setting, videos / announcements management: `ADMIN` (members
  403);
  the member feeds list only published snapshots (a fresh draft is not listed).
* Policies stay shared in both modes; the builder columns hold `perm:policy.manage`.

Every mutation that would reach AWS is replaced at the handler's seam inside the `world`
fixture (deploy start, agent teardown, runtime session stop, the KB / memory backends,
the canary stage check, an S3 fake behind the client funnel), so a cell's
outcome is the **authorization** decision. One test per kind builds one world and walks
every cell on a freshly seeded row (ids carry the cell counter); every mismatch is reported
together, not just the first.

### 2.2 Disagreements

A cell where the running code and the spec disagree is **kept as the spec** and listed in
`DISAGREEMENTS` with the reason; the walk then requires it to keep disagreeing (strict-xfail
semantics by hand — a cell that starts to agree fails the kind's test until it is removed).
Nothing is ever rewritten to match the code. The list is **empty**: every cell answers as the spec says.

### 2.3 Adding a cell

1. Add a `Kind(name, seed, ops, list_ids)`: `seed(world)` inserts the row **as `member`**
   (use `world.cell` for unique names / ids) and returns the id the paths use; `ops` maps
   `list` / `get` / `create` / `update` / `delete` to `(method, path, json, query)` builders;
   `list_ids` extracts the ids of a list response.
2. Add its row to `EXPECTED` (one entry per operation, 5 statuses in `ROLES` order) and, when
   it has a list, to `LISTED`.
3. Run `uv run pytest tests/test_permission_matrix.py -q`; update the size assertion
   (`test_matrix_size_is_what_the_doc_says`) and this page.

## 3. The API contract run — `backend/tests/contract/test_openapi_schemathesis.py`

Schemathesis 4 (`schemathesis.openapi.from_asgi`) generates requests from
`GET /api/openapi.json` and calls the app **in-process** — no server, no socket (every
`socket.connect` is refused for the module), no AWS (the client funnel raises at once with
*add its path to `EXCLUDED_PATHS`*, instead of waiting out botocore's connection retries).
It is authenticated as the administrator the open console grants
(`LAUNCHPAD_ALLOW_OPEN_CONSOLE`), stateless, `derandomize=True`, `MAX_EXAMPLES = 8` per
operation, no Hypothesis database.

| | |
|---|---|
| scope | every `GET` except `EXCLUDED_PATHS`  (routes that only exist against a live account or a running sub-process — discovery, identity, gateway, Logs / X-Ray, memory data plane, S3-backed artefacts, …) and the two pure `POST`s `/api/policy-engines/{engine_id}/validate`, `/api/policy-engines/{engine_id}/format`. No other `POST` / `PUT` / `PATCH` / `DELETE`: those create billable resources, deploy or destroy (the permission matrix covers their authorization). `/v1` is out (key auth, its own tests). |
| checks | `not_a_server_error` (no 5xx at all); `success_schema_conformance` (a 2xx body matches its declared schema); `error_envelope` (every 4xx / 5xx body is the `{code, message, detail}` envelope of `core/errors.py` with a dotted code — the project's error contract) |
| budget | ~90 operations, ≈ 40 s serial; inside the parallel backend step it costs a few seconds of wall time |
| run alone | `make contract` (adds `--hypothesis-show-statistics`) |
| scope guard | `test_the_scope_is_what_the_doc_says` pins the method set, the `POST` allowlist and that no excluded path is exercised |

Why `error_envelope` replaces the stock `status_code_conformance`: FastAPI documents only
the success status and `422` per operation, so every handler-raised `404` / `409` / `503`
would be "undeclared" — while the API's real contract is the envelope on **every** error.
The schema check skips 4xx for the same reason: FastAPI's generated `422` schema
(`HTTPValidationError`, `detail: ValidationError[]`) does not describe the envelope the app
returns (`detail` is `null` for a handler-raised 422). The OpenAPI document does not
declare the envelope (the evaluation slice is pinned by
`tests/contract/openapi_eval_snapshot.json`).

### 3.2 Adding an operation / handling a new failure

* A new `GET` route is in scope automatically. If it needs a live account the run fails
  with the funnel's message — add its path to `EXCLUDED_PATHS` with the API it calls.
* A new side-effect-free `POST` goes into `SAFE_POSTS`.
* A genuine finding (a 500, a non-envelope error, a 2xx that does not match its schema) is
  a bug in the app, never a reason to loosen a check.

## 3b. Property and model tests — memory, KB, credentials, registry (`backend/tests/property/`)

Deep tests for memory, knowledge bases, credentials and the registry:
Hypothesis properties and one `RuleBasedStateMachine` over the real routers / backends on the
hermetic substrate (`tests/memory_fakes.py`, the `MagicMock` vault of
`tests/test_identity_connections.py`, SQLite). Three rules every test follows:

* **every invariant cites its contract clause** in a comment (`memory-backend.md` "Merge
  strategy (v2)", `memory-runtime.md` "Recall", `knowledge-backend.md` "Delete contract" /
  "Error codes", `model-credential.md` "Deletion guard", `users-and-ownership.md` §7–§8,
  `registry-backend.md` "State machine"); thresholds are typed from the contract, never
  imported from the implementation (the one identity function that IS imported —
  `handler._record_id`, so seeds collide the way production does — says so);
* **oracles are differential, round-trip or metamorphic**: a sequential model of the merge
  decision table vs the extractor's job counts and document delta; bytes in == bytes out for
  uploads; the router's refusal order replayed on the request; a paraphrase relation (same
  embedding, other wording → same op class); the registry transition table vs `/action`;
* **a failing shrunk example is a finding, never a reason to weaken the invariant**: it stays
  `pytest.mark.xfail(strict=True)` next to a deterministic repro, and the
  generator that is still expected to pass is narrowed explicitly (e.g. "one op per candidate
  per event") so the boundary of the defect is pinned too.

| file | what it drives | invariants (short) |
|---|---|---|
| `ledger_invariants.py` | **reusable** — `assert_ledger_invariants(SessionLocal)` / `scan_ledger` over the SQLite ledger, `assert_memory_index_invariants(docs)` / `scan_memory_index` over a memory index's documents | no orphan reference-by-convention (agent → KB pin, memory pin, registry record); registry status ∈ the registry transition table, stamps match status, `(workspace, name, version)` unique; KB rows never rest in `DELETING`, data sources inside `kb/<kb_id>/`; memory stores' strategies in the catalogue and merge knobs inside the contract bounds; identity providers one per (workspace, kind, name); memory: `superseded_by` chains resolve and are acyclic, `supersedes` members exist and are retired, no self-supersede, no two ACTIVE records ≥ 0.92 in one facts / preferences namespace. Call it at the end of every state machine / walk. |
| `test_memory_merge_properties.py` | the extractor Lambda (`process_memory_extract`) + the hub backend over one fake substrate; `VectorEmbedder` assigns every text its vector so similarities (0.6–1.0), confidences (0–1 / null / absent) and documents without the merge fields are generated, not guessed | decision table == job counts; document delta == adds + supersedes; soft delete only on resolvable targets with stated confidence ≥ 0.6; history never resurrected; recall ⊆ active, ranked by cosine × 0.5^(age/half-life) × max(conf, 0.5) over the min(4k, 20) over-fetch; caps → one bounded consolidation pass per event, convergence, single/unknown/reused ids ignored; TTL marks ≤ 50 / event, hides on read, never deletes, never the actor summary; paraphrase metamorphic; **seam faults** (`FaultyOpenSearch` replays `OpenSearchError(429/503/502, body)` and `urllib3.exceptions.ReadTimeoutError`) → 503 `memory.backend_unavailable` / 502 `memory.unavailable`, never a traceback or body, store delete still 200, record delete of a gone row 404; the extractor's `RetryableError` classification |
| `test_knowledge_ingest_properties.py` | `POST …/files` with random file lists (0 bytes, the per-file / total caps, non-UTF-8, 50 MB), `kb_ingest` over random documents, random create / attach / detach / delete / delete-data-source walks | refusal order `kb.no_files` → `kb.too_many_files` → `kb.upload_too_large` with no S3 write, round trip of accepted files; every object → exactly one kb-docs record, chunks iff INDEXED; mounted KB → 409 naming each agent once, unmounted → full `cleanup` block, retried delete 404, ingestion-job cache / `kb_cleanup` degrade never 5xx; ledger scan after every step |
| `test_credential_reference_matrix.py` | `DELETE /api/identity/connections/{kind}/{name}` as a 120-cell random matrix: kind × referrers (own / other / admin / deleted pin, model provider, tool auth) × role (admin, member ± `identity.manage`) × shared / isolated × order (delete, repoint, rename provider) | 403 before any guard for a member without the permission; `identity.connection_referenced` before `identity.in_use` before `identity.external_connection` before 404; `referenced_by` / `total` / `truncated` follow the viewer's masked list; repoint lifts, rename keeps; secrets never echoed; ledger clean |
| `test_registry_state_machine.py` | `RegistryMachine` — four actors (config admin, admin account, two members) × register / NULL-creator rows / PUT (description, url, SKILL.md) / DELETE / reimport / `/action` / reads × shared / isolated toggles, `LAUNCHPAD_REGISTRY_SM_EXAMPLES` (default 25) | §8 creator-or-admin on content mutations (403 with the creator detail before any type / status check; NULL creator → admins), §7 reads shared in both modes, registry transitions legal only (409 `registry.invalid_transition` with from / to), description edits keep status + version, content edits → DRAFT + minor bump, decisions never change the version, same-name register refused, deleted → 404 everywhere; invariants: ledger scan, list == model for every actor, live skill records have their files |

Run them alone with `cd backend && uv run pytest tests/property -q -n auto` (≈ 2 min serial; they
are part of the backend step of `make verify`). The properties cap at 40–150 examples with
`deadline=None`; the expected-failure properties run with no shrink phase (`HYP_XFAIL`) so a
known finding costs seconds, not minutes.

## 4. Commands

| what | command |
|---|---|
| the three suites | `cd backend && uv run pytest tests/faults tests/test_permission_matrix.py tests/contract -q -n auto` |
| one fault scenario | `cd backend && uv run pytest tests/faults/test_worker_faults.py::test_judge_recovers_after_a_5xx -q` |
| the matrix, one kind | `cd backend && uv run pytest "tests/test_permission_matrix.py::test_every_cell_of_the_kind_answers_as_the_spec_says[agents]" -q` |
| the contract run alone | `make contract` |
| the model / property suites (§6) | `cd backend && uv run pytest tests/model tests/property -q -n auto` |
| one soak variant (10× steps) | `cd backend && LAUNCHPAD_SOAK=1 uv run pytest tests/model/test_canary_state_machine.py::test_soak_canary_state_machine -q` |
| the seeded fault walks (§6.9; not in `make verify`) | `make graph-faults` (= `LAUNCHPAD_FAULT_WALKS=1`) |
| the loop-engine soak (§6.8; not in `make verify`) | `make graph-soak` |
| the WHOLE soak — every `LAUNCHPAD_SOAK=1` variant: `tests/graph`, `tests/model`, `tests/property` and the engine resilience file (not in `make verify`; about 7,800 tests, 1.5–2 h at 6 workers; once per release; the engine's latency budget runs on its own after the parallel part) | `make soak` (`SOAK_WORKERS=<n>`, default 6) |
| the real-engine interceptor tests (`tests/policy_principal/test_interceptor_real_engine.py` — the Lambda code end to end against the Rust engine; in `make verify`, where they run against the per-worktree release binary `policy-engine/target/release/launchpad-policy-engine` that the gate's policy-engine step builds before the backend pytest step, and SKIP — never fail — while it is absent; `LP_ENGINE_BIN` / `LP_ENGINE_ASSETS` override) | `cd policy-engine && cargo build --locked --release && cd ../backend && uv run pytest tests/policy_principal/test_interceptor_real_engine.py -q` |

| the creation matrix (+ a JSON line per cell) | `cd backend && CREATION_MATRIX_REPORT=/tmp/cm.jsonl uv run pytest tests/test_creation_matrix.py -q -n auto` |
| the fail-early guard + the declaration parity | `cd backend && uv run pytest tests/test_fail_early_guard.py tests/test_method_capabilities.py -q` |
| re-freeze the method declaration fixture | `cd backend && UPDATE_FIXTURES=1 uv run pytest tests/test_method_capabilities.py -q` |

| the property / model tests (§6) | `cd backend && uv run pytest tests/property -q` · `cd frontend && npx vitest run src/v2/scorecard.property.test.ts` |
| the same, 7× the examples | `cd backend && LAUNCHPAD_PROPERTY_SCALE=7 uv run pytest tests/property/test_pipeline_state_machine.py -q` |
| everything | `make verify` |
| the property / model suites | `cd backend && uv run pytest tests/property -q -n auto` |

## 5. Recorded material is not in the repository

A session recorded from a running environment, a corpus or calibration pair set built from
such sessions, and the script that builds one do not go into the repository — not into
`tests/fixtures/`, not anywhere. A test that needs a session writes one by hand
(`backend/tests/evaluation/handmade.py`: made-up ids, names, questions and answers in the
record shape production writes; `handmade_pairs.py` for a calibration pair set) and says
what it expects of it.

Whoever re-runs the judge calibration keeps the pair sets in a directory outside the
repository — for example `~/.launchpad/eval-corpus/` — and names it in
`LAUNCHPAD_EVAL_CORPUS_DIR` (`pairs.json` and `hard_pairs.json` in its `judge_calibration` folder;
`backend/tests/fixtures/judge_calibration/README.md`). `make judge-calibration` /
`make judge-drift` read them from there. The tests that check the sets themselves are skipped
without the variable and say so (`backend/tests/evaluation/recorded_corpus.py`); every other
test runs without it.

| what | command |
|---|---|
| the checks of the real calibration sets | `cd backend && LAUNCHPAD_EVAL_CORPUS_DIR=~/.launchpad/eval-corpus uv run pytest tests/evaluation -q -k calibration` |

## 6. Discovery suites

One section per suite family; every invariant cites its contract clause, a reproduced failure is pinned as a strict `xfail`, and nothing is weakened to go green.

### 6.1 Model tests — canary, chat, governance

Instead of one scenario per test, a **model** drives the real routes through random
programs (Hypothesis `RuleBasedStateMachine`) and checks invariants after every step, each
invariant naming the contract sentence it enforces — never a threshold copied from code —
and preferring **differential**, **round-trip** and **metamorphic** oracles over expected
values. A failing shrunk program is a FINDING: it is pinned as `pytest.mark.xfail(strict=True)` with the minimal repro in the docstring; the invariant is never
weakened to go green, and the random walk steers around a *known* pinned path only so the
gate stays deterministic. Every file runs < 60 s in the gate (`-n auto`); the `@pytest.mark.
slow` soak twins (10× steps / examples) run only with `LAUNCHPAD_SOAK=1`.

| file | model | oracle / invariants | contract |
|---|---|---|---|
| `tests/model/test_canary_state_machine.py` | one canary: every action × caller (creator / the agent's creator, who reads it without having started it / admin) × `allow_non_significant` × drawn verdict × a rollback whose restore build fails (a rule of its own; the fixed walk `test_a_rollback_that_began_accepts_only_the_rollback` holds the state in every run) × a dead action thread (stuck `running_action`) × restart; the AWS-touching actions are ledger emulations writing the real artifacts, `advance` / `complete` / `cleanup` are the real functions with the control-plane / S3 seams recorded | the route answers exactly the model's code and a refusal has **no side effect** (row + seams unchanged): §8 `403 canary.forbidden` first, `action_in_flight`, `stage_not_ready` per the ramp table, the verdict gate codes (`verdict_blocked` / `override_required`); once a rollback began only `rollback` is accepted (evaluation-engine.md §30.10); ledger mirrors the model (status, ramp stage, weights, A/B `RUNNING` while the canary splits ↔ `STOPPED` once it is decided or a rollback began, exactly two owner online configs while live, none + no assignments once `cleaned`); a running canary past setup always owns the agent's routing (the stable endpoint alone once a rollback began) and a decided one never does; `complete` promotes the candidate spec / version; a restart clears a stuck flag with the documented error; NULL creator → administrator-only at every stage; cleanup idempotent | users-and-ownership.md §8, evaluation-engine.md §routing / verdict, testing.md §1.3 (restart sweep) |
| `tests/property/test_chat_concurrency.py` | two tabs on one session (one `TestClient` per tab): send / held send / racing sends (barrier) / reconnect from a seq / refresh / stop / abort-subscription programs over a gated producer; the real SDK terminal error frame (`tests/faults` `Fault.frame()`) at a random position; dead-process turns swept twice; a session state machine | exactly one turn per racing pair (`[200, 409 chat.turn_in_progress]`); `seq` contiguous and unique per turn, POST frames == log, exactly one terminal event; **history == the log replayed through `TranscriptRecorder`** (no lost / duplicate delta); reattach == the events after `from`, ending on the same terminal; claim released; stop ends only the runtime session; a frame fault → one `error` naming `error_type`, partial kept, next send is `turn + 1`; the sweep writes the `interrupted:` row and terminal event exactly once and is idempotent | assistant-turns.md §4, §8.2 (claim, reducer-first, sweep), §8.3 (reattach), §8.5 pins |
| `tests/property/test_cedar_differential.py` | Unicode literals and long (2 kB) statements through `validate` / `format` and the simulator (`policy_bundle.evaluate`; `call_tool` only) | **metamorphic**: `format∘format == format`; a Unicode literal and a long statement validate and decide | policy-backend.md §Decision flow on the hub; policy-engines.md (`validate`, `format`) |
| `tests/property/ledger_invariants.py::scan_control_plane` (+ `test_ledger_invariants.py`) | the control-plane section of the shared scan (`scan_ledger` / `assert_ledger_invariants` run it too): orphan evaluation-plan carrier rows, canaries / assignments / owner-prefixed online configs naming a missing Agent or canary, unknown statuses | every machine runs `scan_ledger(SessionLocal)` between steps, **restricted to the rows it owns** (another test's detached turn driver may land rows in the worker's ledger after that test's table wipe — cross-test leakage the scan must not blame on the walk) | evaluation-engine.md §routing, users-and-ownership.md §8 (creator columns) |

**Waiting on a detached turn.** A wait for a chat turn to finish is a
`Thread.join` on that turn's own driver — recorded through the `LiveTurnRegistry.start` seam by
the `producer` fixture (`Producer.wait_finished(agent_id, session_id)`, teardown
`wait_all_finished()`) — never a poll of the process's thread list: a gated turn held open on
purpose on the model's own session is live by design, so a "no `chat-turn-driver-*`
thread anywhere" predicate would make `fresh_session` fail after its 20 s budget whenever the random
walk picked it mid-turn; the join returns the instant the turn is over, and the budget
(`BUDGET_S`, 20 s × `LAUNCHPAD_TEST_BUDGET_SCALE`, default 1) is reached only on a real hang.

**Writing a rule.** Compute the expected answer from the contract *before* the call, call the
real route, assert the status / code, then assert the ledger did (or did not) change — a
refusal must leave the row and every recorded seam untouched. Keep the AWS seams at the
functions the production code calls (`canary_service.act_*`, `canary_infra.*`,
`purge.agent_*`, `registry_console.*`), never deeper. Reset the example's world in
`__init__` (`tests/model/worlds.py`): the autouse table wipe runs once per test, not per
example.

### 6.3 Creation matrix & fail-early guard — `backend/tests/test_creation_matrix.py`, `backend/tests/test_fail_early_guard.py`

The class of bug is "the
console / API lets a member select a combination the method's generate stage cannot render";
these two suites make it red in `make verify` instead of after the user clicks publish.

#### 6.3.1 The declaration (one source of truth)

`deployer.pipeline.MethodCapabilities` carries, next to the artifact flags, the method's
**creation-time option domain**: `builtin_tools`, `tool_types` (ToolRef types rendered
without auth), `tool_auth_modes` (acting modes of an authenticated rest / mcp tool; empty =
no identity channel), `native_tools`, `protocols`, `memory`, `knowledge_bases`, `byoc_kinds`,
`requires` (workspace resource keys needed from the first stage; a Gateway tool additionally
needs `gateway_id`, a `container_source` artifact `codebuild_project`). Each method declares it at its `register_method` call
(`harness_local.py`, `zip_runtime.py` ×2, `byoc.py`). Three consumers read it and nothing
else:

| consumer | where |
|---|---|
| creation-time validation | `schemas.agent.validate_against_method(spec, caps, workspace)` through `services/method_validation.require_method_support` — called by `POST /api/agents` and `routers.agents._start_redeploy` (every re-publish), before any row / job / AWS call. 422 `agent.method_unsupported {method, field, value, supported}`; 409 `workspace.resource_missing {resource, how_to_fix}`; with the request's `db`, `require_known_references` adds 422 `agent.reference_missing {field, value, kind, how_to_fix}` for a `knowledge_bases[].kb_id` no ledger row of the workspace has (the one ledger lookup of the validator). `agent.builtin_unsupported` is an alias: a `tools.builtin` refusal carries it as `detail.legacy_code`. |
| publication | `GET /api/capabilities.methods[<method>]` = `MethodCapabilities.as_dict()`; `GET /api/tools` builtin rows' `methods` are derived from it (`routers.tools.builtin_methods`) |
| the wizard | `lib/capabilities.ts` (`useMethodCapabilities`) → `lib/agent-spec.ts optionOffered / flagOffered / builtinOffered`; `MethodSections.tsx` **disables** (never hides) a builtin / native tool / protocol / byoc artifact kind the current method does not declare, with the reason as the tooltip; a null declaration (older server, outage) offers everything and the server's 422 decides |

`tests/test_method_capabilities.py` pins `BUILTIN_RUNTIME_TOOLS.keys() == caps("harness").
builtin_tools`, the schema constants (`KB_METHODS`, `TOOL_AUTH_METHODS`, `A2A_CONSUMER_METHODS`,
`SUPPORTED_ACTING_MODES`) to the declarations, and freezes the wire form in
`tests/fixtures/method_capabilities.json`; `frontend/src/lib/method-capabilities.test.ts`
reads that file and pins `BUILTIN_TOOLS`, `SUPPORTED_ACTING_MODES`, `HARNESS_NATIVE_TOOLS`,
`BYOC_KINDS` and the A2A protocol to it. A declaration change re-freezes the fixture
(`UPDATE_FIXTURES=1`) and tells the frontend which constant must follow.

#### 6.3.2 The creation matrix

Dimensions: method (3) × builtin (none / code-interpreter / browser) × tool_type (none /
gateway / mcp / mcp_auth / rest / a2a) × protocol (http / a2a) × memory (on / off) × kb (0 / 1)
× native (none / shell) × byoc_kind (code_zip / container_source / container_image; byoc only);
builtin also carries an unknown name and kb a missing id.
Coverage: a greedy **pairwise** covering array (in-file generator, no dependency) plus every
**single-factor** cell on each method's baseline, plus two degraded workspaces on the
baselines (`ws=no_bucket`, `ws=no_gateway`) — 73 cells, ~20 s on 8 workers. Hermetic: deploy
start stubbed, the Harness renders the vendored fixture template, no AWS client is built.

Per cell exactly one of: (a) `POST /api/agents` → 202 **and** the method's generate stage
dry-runs clean — `harness`: `render_harness_bundle`; `zip_runtime`:
`_generate_code` + `_method_requirements`; `byoc`: `_config` + the static half of
`describe_image` — **and** the rendered artifact mentions every tool the spec mounts (an
unauthenticated mcp URL, `ask_<peer>`, the builtin's callable: a silently dropped tool is as
much a creation-time lie as a render error), **and** the package stage's static precondition
(an artifacts bucket) holds; or (b) a 4xx with no agent row and no job — when the code is
`agent.method_unsupported`, `detail.supported` must equal the declaration. Anything else
(202 + dry-run error, a 5xx) fails the test naming the cell. `KNOWN_RED` lists a red cell
as `xfail(strict=True)` while its bug is open — a fix must remove the
row. `CREATION_MATRIX_REPORT=<file>` appends one JSON line per cell.

#### 6.3.3 The fail-early guard

`CASES` drives each condition classified **moved** (below) through `POST /api/agents` — an unknown
builtin, a builtin on zip_runtime, a Harness mcp with a config-level auth marker,
an unauthenticated mcp on zip_runtime, an mcp without an http(s) URL, a Gateway tool on a
workspace without `gateway_id` (harness and zip_runtime), a `container_source` artifact on a
workspace without `codebuild_project`, byoc without its block, a public registry image, an image
in another account / region, no artifacts bucket (all three methods), a `__LAUNCHPAD_` substring
in member text, the `obo` acting mode — and asserts the declared code with **zero agent rows and
zero jobs**; one case pins that the re-publish route shares the validator and leaves the
stored spec untouched.

The **AST reverse guard** parses every `app/deployer/*.py`, collects each
`raise HarnessRenderError(` / `raise RuntimeError(` and requires it to be listed in
`tests/fail_early_registry.py` — keyed by file + the constant prefix of the message (f-string
placeholders dropped, so line shifts never break it; a message edit does, on purpose) — as
`moved` (with the creation-time code) or `late` (with the reason the request alone cannot
decide it: a package index, the uploaded artifact in S3, ECR, a build step, an internal
assertion). An unlisted site fails naming `file:line` and the message; a stale row fails too.
Nobody can add a new input-only refusal to a stage without classifying it. The byoc
entrypoint / Dockerfile checks are classified **late** (they need the artifact; the upload
response already carries `detected.entrypoint_candidates` / `detected.has_dockerfile` for the
console): the upload route cannot check them, because it does not know the
artifact kind yet.

### 6.4 Property and model tests — auth, workspaces, model roles (`backend/tests/property/`)

Hypothesis (a dev
dependency through schemathesis) drives contract-derived oracles against the real services and
routes; every file is marked `property` and runs inside the ordinary backend pytest step
(the state machines take the longest). A failing
generated example is a FINDING, kept as `xfail(strict=True)` so the gate stays green and a fix is detected the day it
lands. Budgets are capped (≤ 200 examples per property, 12–25 examples × 25–30 steps per machine,
`deadline=None`).

| file | what is modelled | oracle |
|---|---|---|
| `test_admin_guard_model.py` | `RuleBasedStateMachine` over 2–4 administrator rows + a member: role / status / expiry / `extend_days` patches and deletes through `PATCH` / `DELETE /api/users/{id}` (config admin) and `delete_user(actor_user_id=…)` (an admin row) | a `Row` model; a step is refused (409 `users.last_admin` / `users.self_delete`) exactly when the model says the active-admin set would become empty; refused rows unchanged; `active_admin_ids` == the model after every step |
| `test_visibility_switch.py` | 3 reader threads list / read agents as a member while a 4th flips the default workspace shared ⇄ isolated 60 times; a hidden id vs an unknown id; a random sequence of flips and role changes watched by three viewers | every page ∈ {shared set, isolated set} (never mixed); the by-id 404 body and headers equal the unknown-id 404; the §7 rule (NULL / own / a CURRENT admin's) as the list oracle |
| `test_model_roles_matrix.py` | 7 roles × 9 model states (enabled, no tools, disabled row, disabled provider, deleted, embedding, empty, whitespace, unknown) × process events (`cache_clear`, racing sibling build, cold snapshot + `load_overrides`); the referrer rule for model and provider; the precedence differential console > env > yaml > default per role (yaml through a repointed `config.CONFIG_FILE`) | §12.3 rule 1 as `expected(role, state)` (422 reasons exactly; nothing refused reaches the ledger / journal / Settings); 409 `model.in_use` / `model_provider.in_use` naming the role; `effective()` rows after every layer change |

Conventions: test accounts come from `tests/accounts.py`, which calls the service functions
the OIDC callback calls once the provider has vouched for an identity, so a sign-in costs no
network call and no password hash; `AdminGuardMachine` wipes the `users` table in its
constructor, since Hypothesis examples share one test's fixtures; `HealthCheck.function_scoped_fixture` is suppressed only where a
`@given` test deliberately reuses one app across examples and its oracle reads the live state.
Adding a property: write the oracle from the contract page, never from the code; cap the budget;
when it fails on the current code, shrink, then `xfail(strict)` it.

### 6.5 Property and model tests — evaluation (`backend/tests/property/`)

The goal is **finding bugs, not green tests**: Hypothesis generates the inputs, an independent
oracle or a reference model says what the contract promises, and every falsifying example the
current code produces is a FINDING pinned
by `pytest.mark.xfail(strict=True)` (or vitest `it.fails`) until it is fixed
— so the gate stays green and a silent fix turns into a strict XPASS that must be acknowledged.
Hermetic: the run queue, the executor, Logs Insights and the cloud dataset store are the
existing seams / fakes of `tests/evaluation`; no AWS.

#### 6.5.1 Modules

| module | module / subsystem | what is generated | invariants (the contract) |
|---|---|---|---|
| `test_scorecard_properties.py` | `evaluation/scorecard.py`, `GET /scorecard`, `GET /runs/compare`, `POST /runs/{id}/rerun` | snapshot timelines (deployed / not, deployment ends) × runs (stamp / none, scope, creation time); scenario maps; isolated **worlds** (datasets / agents owned by ada / bob / an admin / nobody, runs mixing them, every scope, status and version incl. the unrecorded one); rerun sources (dataset / window / persona, evaluators incl. `[]` and an unknown id, names, descriptions) | `resolve_snapshots` == a six-line reference model of §23's rules; `build_cases` places every scenario once and a side is null only when that run lacks it; **hidden names appear nowhere** in a member's scorecard / list / by-id / compare (string search), the administrator keeps every stored name; **rerun == create**: same status, same error code, same payload modulo `{id, created_at, updated_at, queue_position, name}`, same ledger stamps, the caller as creator; the re-run name suffix is idempotent |
| `scorecard.property.test.ts` (frontend) | `v2/scorecard.ts` (the console owns the composite / regression math) | seeded PRNG (mulberry32; `SEED`, `PROPERTY_EXAMPLES`, default 2000) scorecards: 1–8 runs, random versions / statuses / evaluator sets / 0.01-grid scores, missing judge scores | `fell` / `rose` / `isRegression` fire at exactly −0.05 (composite) / −0.1 (evaluator) and never for less (float slack); a same-version re-run is noise (`sameVersion`, never `regression`); the headline signal is `act` ⇔ the rule; the version matrix lists each version once, newest first, every scored run counted; composite ∈ [0, 1] or null |
| `test_pipeline_state_machine.py` | `evaluation/pipeline_routers.py`, `POST /datasets/upload` | a `RuleBasedStateMachine`: create (by name / existing dataset, random source filter) · start · finish (the captured thread body) · run again · **restart** (cleared `_live_runs` + the startup sweep) · **reap** (a running row whose thread is gone) · update · delete · vary the session listing (subset / failing); random JSONL (prompt / scenario / persona items with arbitrary Unicode, blank lines, non-object lines, broken JSON, duplicate scenario ids) + explicit boundaries (U+2028 / NEL / FS inside a string, CRLF, 201 items, a 1.1 MB line, 100 000-deep nesting, invalid UTF-8) | status moves only `idle|succeeded|failed → running → succeeded|failed`; a previous outcome stands until the run ends; **one output dataset per pipeline** and every later run appends to it; the dataset stays valid (≤ 200 items, unique scenario ids); `added ≤ matched ≤ scanned`; a failed run names its error; `running` rows reaped to `failed` with `PIPELINE_RESTART_ERROR`; the upload is a precise 4xx or a 201 whose `item_count` equals the valid lines of an independent oracle — never a 500 |
| `test_online_fault_matrix.py` | `strands_eval/jobs_online.run` (the online worker handler) | per evaluator a homogeneous judge-fault queue (mid-stream 5xx `EventStreamError`, 500 `ClientError`, botocore read timeout, throttle, non-transient `ValueError`) × count 0–4 × a cancel at a random second of the simulated clock × the transient back-off | the handler returns and the waits are bounded by the schedules; `done.json` is `COMPLETED` or `STOPPED` — `STOPPED` ⇔ the cancel marker was written; ≤ 1 record per (session, evaluator), exactly 1 on `COMPLETED`, unique ids, `result_count` = records; one session settles each evaluator per §17 (< 3 transient → scored, ≥ 3 → one error record typed as the cause; ≤ 3 throttles → scored, 4 → error; non-transient → one attempt); a cancel is honoured within one slice |
| `test_evaluator_role_matrix.py` | `services/model_roles.py` × `model_registry.update_model`, `POST/PUT /evaluators` | random role → model assignments over four rows (tool-capable / no tools / disabled / the stand-in gateway's Kimi row) + the two full-matrix examples; 200-char descriptions of arbitrary Unicode | each `PUT /api/settings/model-roles/{role}` answers as the role's rules say (`empty` / `disabled` / `no_tool_use` / 200); disabling a model is 409 `model.in_use` listing EXACTLY the roles whose effective value it is (Kimi carries `failure_detection`), 200 otherwise; GLM answers `model.is_default` first; 200 chars accepted, 201 refused (create and update); a run refuses a judge whose model was disabled since |
| `test_insights_window_properties.py` | `POST /runs {mode: insights, lookback_hours}` | hours 1…336 with zero / some sessions; 0, −1, 337, 720 | zero sessions → 409 `run.no_sessions` naming the hours, one discovery over exactly the window, no row; with sessions → 201, `window:<N>h`, ids pinned and never re-read; out of bound → 422 without a query; an evaluators-mode window is not resolved at submit |

#### 6.5.2 Conventions

* **Example counts** scale with `LAUNCHPAD_PROPERTY_SCALE` (default 1; the directory is ≈ 66 s
  wall under `-n auto`, ≈ 3 min serial — a longest single test of ≈ 15 s is the budget).
* **HTTP properties clean up per example** (`_wipe()`): the autouse table wipe of
  `conftest.py` runs once per TEST, not per Hypothesis example, and the auth-enabled worlds keep
  their members (`tests/test_visibility` fixtures) across examples. Hypothesis'
  `function_scoped_fixture` health check is suppressed on purpose for these.
* **Every invariant cites its contract line** in a comment or docstring (`evaluation-engine.md`
  §17 / §21a / §23, `users-and-ownership.md` §7 / §8, `model-registry.md` §9 / §12, the `api.md`
  route rows) — a number is never copied from `scorecard.ts`, `compare.ts` or the Python. Where
  no contract line exists the invariant is a **differential** (the real `v2/scorecard.ts`
  bundled with the repo's esbuild and run under node against the backend rule on one grid;
  rerun vs new run).
* **Prefer differential / round-trip / metamorphic oracles** over expected values: renaming a
  dataset changes `benchmark.label` and nothing else; the page order and the other runs never
  change a run's version; permuting a run's sessions never changes the case pairing; a
  reference model written from the doc (`_reference` for §23, `_oracle` for §21a); the request
  body itself (rerun vs create). A property that re-derives the implementation's formula is
  not a property.
* **Fault bodies are real shapes.** Copy the fields the fakes emit from a recorded incident —
  `tests/faults/conftest.py`, the seam recordings under `tests/fixtures/seams/` (cite the fixture file; copy
  only the fields, keep them redacted) — never an invented `RuntimeError("boom")`.
* **A falsifying example is a finding, never a reason to loosen the property.** Keep the
  shrunk example as an explicit `@example`, mark the test `xfail(strict=True)` and say in the reason what is wrong.

### 6.6 Consistency layer — `backend/tests/consistency/` + `backend/tests/property/`

This layer holds *consistency assertions*: UI option sets == interface capability
declarations; navigation == permission matrix. They
live in the backend suite (hermetic, part of `make verify`'s backend pytest step) and read the
frontend **as text** — there is no TypeScript runtime in the Python suite, so `nav.ts`,
`lib/capabilities.ts` and every `export const X = [ … ]` under `frontend/src/lib/*.ts` are parsed
with regexes while the backend twin is imported. Every assertion is a differential between two
sources the contracts say must agree; none copies a value out of either.

#### 6.6.1 `tests/consistency/test_surface_consistency.py`

| section | left side | right side | contract |
|---|---|---|---|
| (a) navigation | `v2/nav.ts` entries (`to`, `feature`, `admin`) | `core/features.FEATURES`, `core/route_policy.ROUTE_POLICY` (per-page API prefix table `NAV_API_PREFIXES` in the test), `lib/capabilities.ts::PATH_FEATURE`, `App.tsx` routes, `GET /api/capabilities` with each feature off, the features.md backend-boundary table (404 unmounted / 503 `feature.unavailable`) | features.md, route_policy.py docstring |
| (b) option lists | `INVENTORY`: every exported string array under `lib/*.ts` with its relation (`==`, `==list`, `<=`) to a named server set — or `None` = UI-only vocabulary, listed so the review sees it | `_server_sets()` imports: `harness_tool_access`, `routers/tools.BUILTIN_TOOLS`, `schemas/agent` Literals / model fields / `allowed_model_ids()`, `services/governance`, `evaluation/online_evaluators`, `strands_eval/evaluators.LEVELS`, `workspace_bootstrap.STAGE_ORDER`, `opensearch_http.MERGE_SETTINGS_*`, `registry_local`, `users.AGENT_PERMISSIONS` | the frontend comments naming their twin ("mirrors backend … exactly") |
| (c) error codes | `apiErrors.*` locale keys | the backend error-code registry: every `AppError(` / `NotFoundError(` / `envelope(` literal, f-string codes as patterns, prefixing helpers (`_error("suffix")` → `prefix.suffix`), `AWS_ERROR_MAP`, `OPENSEARCH_ERROR_MESSAGES` | core/errors.py, `lib/api.ts::localizedMessage` |
| (d) locale usage | static `t("…")` keys (plural-aware: `k` resolves through `k_one` / `k_other`), dynamic prefixes, data literals | `locales/{en,zh-CN}/common.json` | `scripts/i18n_check.py --strict` |

Adding a hard-coded list to `frontend/src/lib/*.ts` fails
`test_the_inventory_covers_every_exported_string_array_in_lib` until it is classified in
`INVENTORY`; a list that drifts from its twin fails its matrix cell. `KNOWN_DRIFT` holds a
drifted cell with strict-xfail semantics, like the permission matrix's
`DISAGREEMENTS`; it is empty.

#### 6.6.2 `tests/property/` (Hypothesis, module properties)

| file | oracle | depth |
|---|---|---|
| `test_workbench_matrix.py` | the §7 visibility rule recomputed from the drawn ledger state, and `GET /api/agents` / `GET /api/eval/runs` as the same viewer | 40 ledger states × 4 viewers × 2 modes |
| `test_trace_properties.py` | the raw span list (no loss / no duplication / nesting / depth / stable sibling order); real `ClientError` codes and `GetQueryResults` statuses → `502 observability.query_failed`, the Chat rail's `unavailable_reason`; malformed rows → never a bare 500 | 300 forests, 40 API trees, 6 start faults × 5 routes, 3 terminal statuses, deadline, 10 row shapes |
| `test_announcement_lifecycle.py` | a `RuleBasedStateMachine` model (revision, draft, snapshot, publish time) under an injected `announcements.datetime`; both projections recomputed after every step; 8 racing writers | 25 runs × 20 steps |
| `test_video_routing_matrix.py` | `ROUTE_POLICY` for roles × every `/api/videos*` route; a row model for publish / withdraw / republish sequences against the member catalog; the request body for chapter round trips | 16 routes × 3 roles, 40 sequences, 60 chapter lists + boundary table |
| `frontend/src/v2/pages/videos/routing-matrix.test.tsx` | `legacyVideoManagementToV2` as the landing oracle for 2 roles × 8 entry URLs; the flag-off shell; `useVideoPlayback` seek clamping at 0 / D / D+1 / NaN | vitest |

### 6.7 Lifecycle graphs — prime paths, edge pairs and the loops (`backend/tests/graph/`)

Where §6.1 lets Hypothesis walk a
model at random, this layer enumerates the walk: one **lifecycle graph per entity**, every
edge **citing the contract sentence** it enforces, and a generator that turns the graph into
the finite set of paths a tester would want to see run on every build.

**The graphs** (`tests/graph/graphs/*.yaml`, loaded and validated by `tests/graph/paths.py`):

| graph | nodes → edges | what the edges are |
|---|---|---|
| `agent` | absent · deploying · active · failed · redeploying · redeploying_cold · deleted — 28 | create (202 / 422 `name_reserved` / 409 `name_exists`), the job finishing (active / failed / cancelled when the row was marked deleted mid-job), redeploy (202; refused 409 `deploy_in_progress` while a job is live), the failed update-mode job that keeps the live version, delete (200 / 409 / 404 / 403 for another member), chat on every state |
| `chat_session` | none · open · open_v1 · live_turn · ended — 22 | a gated live turn, 409 `turn_in_progress`, reattach (replay == the POST's frames), the `/v1` entrance on the same session (differential), END SESSION, 409 `session_ended`, every by-id route for another member (404) and the administrator (409 `turn_not_yours`) |
| `eval_run` | absent · queued · completed · completed_dataset_gone · failed · stopped · deleted — 23 | create (201 / 400 `agent.not_active` / 422 `no_evaluators`), the held queue dispatching into the hermetic worker (completed / failed), stop (202 queued / 409 terminal), delete (200 failed·stopped / 409 completed / 404), recheck, rerun (differential against `POST /runs`), compare (200 scenario-aligned / 422 with a queued side), the dataset's in-use guard before and after the run finished |
| `runtime_canary` | absent · fresh · ready · traffic_sent · verdict_recorded (each of the three once per ramp stage) · rollback_began · completed · rolled_back · cleaned — 46 | the ramp (setup → traffic → verdict → advance → … → complete at 1/99), every `stage_not_ready` refusal, 422 `dataset_required`, 404 `canary.not_found` for another member on every action, `verdict` included (users-and-ownership §7.6: a canary is its starter's, the agent's creator's and an administrator's; users-and-ownership §8's 403 for the agent's creator on a canary somebody else started is `tests/model/test_canary_state_machine.py` and `tests/test_mutation_ownership.py`), rollback as the safety valve, a rollback whose restore build fails (still running, split `STOPPED`, only `rollback` accepted, the retry finishes it — evaluation-engine.md §30.10), idempotent cleanup, create refusals (400 `agent_not_active`, 409 `already_running`) |
| `memory_record` | absent · active · superseded · soft_deleted · consolidated · gone — 14 | the extractor's `add` / duplicate / `update` / `supersede` / `delete` (≥ 0.6 soft, < 0.6 noop) / consolidation over the cap, `list_records` hiding inactive rows, the console delete (200 / 404 `memory.not_found` / 403 `record_forbidden`) |
| `reference` | wired · agent_gone · agent_gone_memory_gone · run_done · run_done_dataset_gone · canary_done · canary_done_evaluator_gone · kb_gone — 23 | every cross-entity guard: KB / memory / dataset / evaluator deletes while an agent, run or canary points at them (409 `*.in_use` / `has_attached_agents`, 403 for a member's `force`), the same deletes once the referrer is gone or finished, and what the deleted agent's id answers on chat / run create / canary create |
| `workspace` | absent · registered · probed · s_validate … s_policy (one node per stage, the job interrupted before the next) · ready · failed_early · failed_mid · detached · purged — 38 | register (201), the validate-only probe (202 → job succeeded, status handed back), the full job one stage per edge through the real `execute_bootstrap_job` (interrupted / resumed between every pair), a permission denial at `validate-access` and a foreign-bucket failure at `storage`, the resume from both (carried-forward stages), detach (200 / 409 `in_use`), purge (200 with `resource_keys` / 409 `purge_refused`), 409 `bootstrap_conflict`, 422 `bootstrap_stages_unsupported`, 409 `workspace.not_ready` writes, 403 for a member, 404 after removal (§6.10) |
| `policy_principal` | absent · engine_created · policy_published · attached_a · attached_ab · decided · audited · a_unguarded — 13 | one policy ENGINE attached to two gateways — the Global AgentCore Policy model of contract amendment 11 : the administrator creates an engine (201; a member's 403 and a duplicate name's 409 `policy_engine.name_taken` as refusals), publishes a policy into it (201 draft `log_only` → publish → promote; the engine's ONE Dogwood set installed on every fake shard under the ENGINE id as `<engine>-<n>`, no bundle written yet), attaches it to gateway A in `ENFORCE` (200; the `/3` bundle written BEFORE the Lambda attach; `enforce` spelling → 422 `gateway.policy_engine_mode_invalid` rewrites nothing) and to gateway B in `LOG_ONLY` (two bundles naming the same set, differing only in gateway and mode), deleting the attached engine → 409 `policy_engine.attached`; the interceptor Lambda in-process over each bundle decides the SAME denied call — refused through A (I8 `-32002`, line `mode: ENFORCE`, `gateway_id: A`) and passed through B with a `would_deny` line (`LOG_ONLY`, `gateway_id: B`); the hub ingests both lines (`gateway_id` / `engine_id` per row, `ingested_at`) and `GET /api/policy-engines/{eid}/decisions?gateway_id=` filters per gateway; detaching A (200) rewrites bundle A with `attachment: null`, detaches the Lambda, leaves B and the rows alone, and a call through A then passes without a line (unguarded). Every edge cites an amendment-11 sentence |

Rules of a graph file: `kind: refusal` edges are self-loops (the executor asserts they wrote
NOTHING — a per-table sha256 over the sorted rows' full column tuples of 19 ledger tables, plus
the world's own stores, is compared before and after, so an in-place UPDATE counts as a write);
every edge has `cites: [<contract id>]` resolving to a `{doc, section, quote}` entry whose
`quote` is `…`-separated VERBATIM fragments of the cited document (`test_paths.py` asserts every
fragment appears there after alnum-only normalisation — a paraphrase cannot detect contract
drift), or a `gap:` text with a `register:` id — **an edge the contract does not name is a finding**, never a
threshold copied from code (`validate()` refuses a file that breaks any of this; nodes must
be reachable). The `ui:` block names the V2 page / view and the inventory `data-testid`s that
take the edge, or `null` for an edge that is not a console action.

**The generator** (`tests/graph/paths.py`, `tests/graph/test_paths.py`): **prime paths** =
maximal simple edge paths (no node repeats, a closing cycle allowed; a refusal loop is a prime
path of its own — "reach the state, attempt the refused action"); **edge pairs** = every
`(e1, e2)` with `e1.dst == e2.src`; a **test path** = the BFS shortest prefix from the initial
node (edges in id order, so the output never depends on dict ordering) + the requirement. The
pairs a prime test path already contains as a contiguous pair are not generated again; the
soak twins (`LAUNCHPAD_SOAK=1`) walk every pair. `uv run python -m tests.graph.paths --paths`
prints every path; 207 edges → 248 prime paths and 801 edge pairs across the eight graphs.

**The API executor** (`tests/graph/executor.py` + `test_graph_<graph>.py`, in `make verify`,
each file < 60 s under `-n auto`): one **world** per graph on the auth-enabled console (ada the
creator, bob another member, the administrator — `tests/test_visibility`), the AWS seams the
sibling suites already own (the pipeline stages replaced by recording fakes, the canary
`Seams`, the memory `World`, the hermetic eval worker behind a held
queue, the gate-able chat `Producer`). An `edge_<id>` method per edge performs the action
through the real route and asserts the status / code the contract names (`Edge.expect`); after
EVERY edge the shared ledger scan (`ledger_invariants.scan_ledger`, restricted to the rows the
world created) and the memory index scan must be clean. Staging an edge needs (a second
completed run for a compare, an older revision for a stale reject) happens in `World.before`,
before the refusal snapshot — so staging is never mistaken for a write the refused call made.
A path through an edge no world can drive is **skipped** with the reason from `UNDRIVEN` (none
today); a path through a known finding is pinned `xfail(strict=True)` from `XFAIL`. The
`make graph-coverage` run records the edges / paths walked per worker and writes
a coverage report (Markdown and JSON): every edge, prime path and edge pair is covered, and an
uncovered edge is exactly a pinned finding.

**The UI executor** (`tests/e2e/cn/graph/`, NOT in verify): `edge-controls.mjs --check` joins
every edge's `ui.controls` with the control inventory offline (about half of the prime paths are walkable
on the console; the rest are api-only by design); `--walk --live`
walks the walkable prime paths on a deployed console through the inventory selectors, asserting
the recorded effect and the graph's status per click — it refuses to start without the flag and
the test-host env, and by default runs nothing live. Design in `tests/e2e/cn/graph/README.md`.

### 6.8 Loop engine — random walks, neighbourhood re-exploration, cross-graph walks, soak (`backend/tests/graph/`)

The loop engine keeps the graphs of §6.7 *running* instead of green: the enumerated prime
paths and edge pairs cover every edge and every adjacent pair exactly once, so after one run
they stop finding; the loop engine drives the same worlds through histories the enumeration never
builds, and treats every failure as a finding to shrink and pin.

**Random walks (`tests/graph/walks.py`, `test_<graph>_walk[seed]`).** A walk of 20–60 edges
draws the next edge uniformly among the edges enabled at the current node — refusal self-loops
included, so a refusal is attempted in the middle of a long history (create → redeploy → delete
→ create-again → …). It is a pure function of `(graph, seed)` (`random.Random(seed)`, edges
sorted by id before the draw), so a failing seed replays byte-identically anywhere. The executor's
per-edge oracles run after EVERY step (`World.step`: the edge method's contract assertion, the
per-table sha256 digest on every refusal, the own-id ledger scan and the world's extra scans). A
walk stops early only at a dead end (a node with no enabled edge; `memory_record.consolidated`).
Edges a world pins `XFAIL` are excluded from the draw — the neighbourhood owns them — so the walk
keeps exploring instead of stopping at a known failure. Budget: 8 seeds per graph in `make verify`
(64 walks over the eight graphs), 200 seeds per
graph under `LAUNCHPAD_SOAK=1`. Each world module exposes a `make_world` factory (a fresh world
per call); `world` is `make_world()`.

**Shrinking before registering.** A failing walk is cut after the failing edge, then every
*cycle* of the prefix (a sub-sequence that leaves and re-enters the same node; a self-loop is the
shortest) is removed — longest first — while the same edge keeps failing with the same exception
type (`walks.Failure.same_as` compares the failing edge id and the exception TYPE only, not the
message: a shrink that turns a 409-mismatch into a digest violation at the same edge is accepted
as "the same failure" — read the final message, not just the label), each attempt on a fresh
world (≤ 40 replays). The result is the minimal edge sequence a
finding carries; its `repro-hash:` is `walks.repro_hash` (sha1 of the lower-cased,
whitespace-collapsed label, first 8 hex). A shrunk sequence whose hash is in `walks.KNOWN`
is a known finding and xfails at runtime; the dedicated strict pin lives next to the graph's
walk test; everything else fails with the finding's full text (walk id, length, minimal label,
hash, the oracle's message). `walks.FINDINGS` / `crossgraph.FINDINGS` are the append-only ledgers
of the findings the engine opened; the loop-engine table counts them per graph.

**Neighbourhood re-exploration (`tests/graph/neighbourhood.py`, `test_<graph>_neighbourhood`).**
A pinned edge is one a finding touches: the YAML `register:` ids (contract gaps), the world's
`XFAIL` table (a reproduced finding, strict xfail) and its `FIXED` table. A flipped pin stays in
the set as FIXED, so its neighbourhood keeps running green instead of vanishing with the fix.
Around every pinned edge `p` three requirement kinds are generated, each prefixed from the initial
node and run as its own test id `<graph>/<register>/<kind><n>`: every edge pair whose two edges lie
within line-graph distance 2 of `p` (edges are adjacent when one ends where the other starts;
distance = hops over that adjacency), every connected 3-edge **window** through `p` (`a>p>b`,
`p>a>b`, `a>b>p`) and every prime path containing `p`. Paths through an `XFAIL` edge are
`xfail(strict=True)`, so the moment a fix flips the pin the whole neighbourhood runs green or
fails loudly. Only the **windows** run in `make verify` (`neighbourhood.VERIFY_KINDS`): the prime
paths through a pinned edge are the prime shards' own tests already and the distance-2 pairs
re-run enumerated paths, so both run under `LAUNCHPAD_SOAK=1` only
(`test_soak_<graph>_neighbourhood_pairs`). **Per-file budget (< 60 s alone under `-n auto`):**
the unrolled canary graph spreads over three files — `test_graph_runtime_canary.py` (prime paths,
shard 0 of 2: `executor.params_for(…, shard=(0, 2))`), `test_graph_runtime_canary_primes_b.py`
(shard 1) and `test_graph_runtime_canary_loops.py` (edge pairs, walks, neighbourhood).

**Cross-graph walks (`tests/graph/crossgraph.py`, `test_graph_crossgraph.py`).** The reference
graph names every cross-entity guard once; orphaned references live in the histories around those
edges. A cross walk interleaves two worlds on one shared
entity — `agent × runtime_canary` and `agent × chat_session` on the agent the agent graph created,
`dataset × eval_run` with an administrator's `?force=true` delete of the replayed dataset — one
seed drawing which side moves at every step and the step in the middle third at which the
**delete is injected**. Each side keeps its own graph expectations; the composite adds the cross
rules the contracts name: the agent's `DELETE` is `409 agent.in_use` while a canary on it is
`running` (agents.md §1.1) else 200 (its refusals are enumerated, a live chat turn is not one);
after the delete every `/api/chat/{id}*` route and `/v1` answer `404 agent.not_found` and write
nothing (api.md "Error codes"); while the agent is `deploying` every chat send and `/v1` invoke
is `409 agent.not_active` and a second canary create is `400 canary.agent_not_active`; the canary's
`complete` / `rollback` while the agent's deploy job is live is the shared `409 agent.deploy_in_progress`
(agents.md §1.2 + architecture.md "Spec snapshots": both publish the live version);
after the forced dataset delete a new run / rerun is the dataset's 404 (evaluation-engine.md §23) and the queued run
still completes from its own copy of the items (evaluation-engine.md §22). After EVERY step both worlds' own-id scans
and `crossgraph.dangling_references` run — a status-aware scan that treats a `deleted` Agent
named by a LIVE referrer (a `running` canary, an ACTIVE run) as dangling. 6 seeds per pairing in
verify, 60 under soak.

A cross walk can inject two more things besides the delete:

* a **redeploy** of the shared agent (`Plan.redeploy_at`, soak-only except on `agent × run`).
  While a canary runs on the agent it answers the delete's `409 agent.in_use`.
* a **visibility flip**. The administrator sets `resource_visibility` to `isolated` at one
  middle-third step and back to `shared` in the last third. While isolated, every other-member
  edge (`MEMBER_EDGES`) must answer the kind's existing not-found and write nothing
  (users-and-ownership.md §7).

The other pairings:

* `agent_x_run` runs the evaluation-run graph on the agent the agent graph created and injects
  the delete and the redeploy while runs are queued or finished. A run or rerun on a non-active
  agent is `400 agent.not_active` (evaluation-engine.md §23).
* `agent_x_kbmem` has an agent whose spec mounts a knowledge base and pins a managed memory
  store, a live chat on it, and the KB and memory deletes (plain and `?force=true`) landing at
  their own steps. They answer `409 kb.has_attached_agents` and `409 memory.in_use` while the
  agent lives, and 200 once it is deleted.
* `canary_x_dataset` deletes the canary's replay dataset mid-walk. Every later
  `traffic {dataset_id}` is the dataset's 404 and the canary row is unchanged.
* `agent_x_offboarding` walks the chat graph on a member's agent while the administrator
  disables and then deletes that member. A non-active account's cookie is no session (401
  `auth.required`, nothing written). The member's `/v1` access credentials end in the same
  request (api-access.md §2, §7). A live turn started before runs to `done`, and the deploy job
  keeps running. The agent and sessions keep their creator, so under `isolated` another member
  reads the agent's 404.

A known finding is pinned narrowly. `Cross.expect(…, symptom=…)` raises `RegisteredSymptom` only
for the observed symptom. The dedicated test is `xfail(strict=True, raises=RegisteredSymptom)`,
and the `PINS` predicate xfails a walk only on that type at that step. A refusal that still
writes, a dangling reference or any other oracle failure there FAILS.

**The refusal × non-happy-state matrix (`tests/graph/refusal_matrix.py`,
`test_graph_refusal_matrix.py`).** Every refusal edge of the agent, chat, canary and run graphs is
attempted while the subject is in each other non-happy state — the shared agent moved through
REAL transitions (`redeploy` → a live update job, `redeploy_succeeds`, `delete_active`), the
caller the creator / another member / the administrator, the workspace `shared` / `isolated`,
the body valid / empty. A **gate** is one contract-cited reason to
refuse with the answer it names (users-and-ownership.md §7's hidden-id 404 · api.md's deleted-agent 404 · the deploying
agent's 409 `agent.not_active` / `deploy_in_progress` · users-and-ownership.md §4 / §8 ownership 403 or the personal
session's 404 · the schema's 422 · the edge's own refusal); `resolve` lists the gates that apply
to a cell and, where a contract sentence orders them (`KNOWN_ORDER`), the expected answer. Per
cell: the per-table digest is unchanged (a refusal
writes nothing), a hidden id answers exactly the kind's 404 (anything else is a **leak**),
the answer is one of the applicable gates' (else **unexpected**, a finding to shrink),
and a cell whose applicable gates nothing orders is an **unordered pair** — a documentation gap
listed once per (route family, pair) in `REGISTERED_PAIRS`. Verify runs every state × caller ×
visibility with a valid body plus the creator's empty-body cells; the soak runs the full grid.
Cells that cannot be reached are never faked: a running canary refuses the redeploy / delete that
would move its agent (agents.md §1.1), so those cells are skipped, and every skipped (state,
reason) is written per test next to the cells that ran. The agent graph's own refusals at
`absent` / `deploying` / `redeploying_cold` run on a second agent brought there through the agent
graph (`drive_second_agent`). `LAUNCHPAD_MATRIX_REPORT=<path.jsonl>` appends every test's
observations.

**The strip / unlink oracles (`test_graph_strip_oracle.py`)** cover every force / delete seam of
the self-hosted ports: the KB force strips every mounting
agent (creator's, another member's) and refuses as a whole while a mount is `deploying` (409
`agent.deploy_in_progress`, nothing written); the memory store delete is
409 `memory.in_use` while a live agent pins it and `404 memory.not_managed` once dropped; the
dataset / evaluator admin force deletes with `forced: true` while the referencing rows keep
their dangling id (evaluation-engine.md §22 — a queued run's `dataset_id`, an online config's evaluator).

**Modelling rules.** (1) An edge method that branches
on a history flag (`if self.dataset_deleted: expect 404`) is a hidden node: the contract's answer
differs by history, so the node splits (`eval_run.completed_dataset_gone`; the reference graph's
`*_again` refusals) and the method asserts the history instead. (2) A counter the contract bounds
is unrolled, never cycled: the canary ramp has three named stages, so `ready /
traffic_sent / verdict_recorded` exist per stage and `advance_at_final` is a refusal.
(3) An edge method never performs other edges' work.

**Soak (`make graph-soak`).** `LAUNCHPAD_SOAK=1`: every edge pair of every graph (the §6.7 soak
twins), 200 random walks per graph, 60 cross-graph walks per pairing — about six minutes on a
32-core host. A round is never a replay: `LAUNCHPAD_LOOP_ROUND=n` (default 1;
`LAUNCHPAD_LOOP_ROUND=2 make graph-soak`) makes the soak draw walk seeds `[(n-1)·200, n·200)` and
cross seeds `[(n-1)·60, n·60)` while the verify shape (8 walks per graph, 6 cross walks per
pairing) stays fixed for a deterministic gate.

**The stop rule.** The loop runs round after round with no fixed cap: a
round that FOUND bugs (reproduced, classified, pinned — product, test and documentation findings
all count) is followed by a round with the SAME method, a round that found NONE must be followed
by a DIFFERENT method (walks → cross-graph interleaving → fault-injected walks on the recorded
seam error shapes → time-shifted walks with clock injection → role-swapped walks → concurrency
pairs → …), and the loop STOPS only after THREE CONSECUTIVE zero-yield rounds — any finding resets
the streak. Rounds are the append-only ledger `tests/graph/loop_rounds.yaml` (round, date, method,
finding ids); `loop_report` renders them into the coverage report, one line each.

### 6.9 Fault-injected walks — the recorded seam shapes replayed mid-walk (`backend/tests/graph/faults.py`)

The walks of §6.8 run over a *healthy* stubbed AWS. The fault-injected walks keep the same
worlds, the same graphs and the same walk
generator, and make the data plane answer the way it really does when it fails.

**The shapes (`faults.SHAPES`, `backend/tests/fixtures/seams/README.md`).** Every shape is what
the service really answers (a recorded answer, or a shape another test already pins), never a
hand-rolled `RuntimeError("boom")`:

| family | shapes | recorded where |
|---|---|---|
| `5xx` | Runtime `InternalServerException` as a `ClientError` and as the SDK's terminal error frame; OpenSearch 503 (no master) / 502 (HTML bad gateway); S3 `InternalError` | `tests/faults/conftest.py`, `test_memory_merge_properties.REAL_FAULTS` |
| `throttle` | Runtime `ThrottlingException` (client + frame); OpenSearch 429 `es_rejected_execution_exception`; S3 `SlowDown` | same |
| `timeout` | botocore `ReadTimeoutError` with the real `/runtimes/<arn>/invocations` endpoint URL; the read-timeout SDK frame; urllib3 `ReadTimeoutError` with the real pool text | `seams/agentcore-runtime/invoke_read_timeout.json`, `seams/opensearch-memory/read_timeout.json` |
| `frame` | the agent template's terminal error frame (`no workload access token …`); the **partial frame** (a line cut after 300 characters, as a connection dropped mid-line leaves it) alone and after healthy Converse deltas; the eval worker's `REJECTED` JSON body | `seams/agentcore-runtime/invoke_stream_success.json`, `invoke_second_turn_same_session.json`, `eval_worker_invalid_job_payload.json` |
| `not_found` | Runtime data-plane 404 (`No endpoint or agent found with qualifier 'DEFAULT'`); OpenSearch `index_not_found_exception`; SSM `ParameterNotFound` (HTTP **400**, empty message); S3 `NoSuchKey` | `seams/agentcore-runtime/invoke_unknown_runtime.json`, `seams/opensearch-memory/index_not_found_404.json`, `seams/ssm-getparameter/get_parameter_not_found.json` |
| `access_denied` | the IAM identity-policy 403 body (role ARN inside), the OpenSearch 400 `parsing_exception` body; a Runtime `AccessDeniedException` built from the IAM sentence of the OpenSearch fixture (no fixture holds the Runtime's own text, and the shape says so); S3 `AccessDenied` | `seams/opensearch-memory/iam_identity_403_instance_role.json`, `search_bad_query_400.json` |
| `conflict` | `ConflictException` "The agent is currently being modified by another operation. Current status: CREATING." (the console answers it with 409 `aws.conflict`); `RetryableConflictException` (api.md END SESSION) | `seams/console-api/agents_delete_seam-probe-unsupported.json` |
| `absent` | the runtime already gone on readback (`RUNTIME_ABSENT`); an eventually-consistent EMPTY OpenSearch read | the wrappers' own return values |
| `interrupted` | a `BaseException` that kills the worker mid-step (the pipeline's `except Exception` never sees it — the job is left exactly as a process death leaves it) | `tests/faults/test_restart_sweeps.py` class |

Browser shapes (`stop_browser_session_already_stopped`, `get_browser_session_unknown`) are in the
fixtures directory for the catalogue; no lifecycle graph reaches the Browser seam, so they are not
served. The runtime-canary graph has no fault world here: its seams are
ledger emulations (`tests/model/test_canary_state_machine.Seams`).

**The hook.** `World.fault(edge, shape) → Outcome` is implemented once per graph in
`tests/graph/fault_seams.py` (`AgentFaults`, `ChatFaults`, `EvalRunFaults`, `MemoryFaults`,
`ReferenceFaults` — subclasses of the §6.7 worlds). For ONE step it re-points the seam the edge
reaches — the agent world's recording fake stage (`hooks[stage]` raises the shape inside
`provision` / `deploy` / `register`, exactly where the real stage lets the botocore exception
propagate), `zip_method.delete_agent_resources`, the chat producer or the real invoke chain over a
fake data plane for the SSE-level shapes, the `/v1` sync wrapper, the StopRuntimeSession plane,
the eval worker's `invoke_errors` / judge, the extractor's and the hub's OpenSearch (a once-only
fault at the candidate read or at one of the op's writes; the hub's `get_doc` / `delete_doc` /
`update_doc` / `search`), the memory store's S3 / OpenSearch purge, the KB cleanup steps — drives
the edge, judges the answer, and returns the node the CONTRACT says the entity is in now
(`fault_dst`, pure: the walk is planned from it). The classmethod `fault_shapes(edge, family)`
says which shapes an edge can serve (with `at` variants: the stage, the OpenSearch method, the
replay attempt).

**The oracles — every one cites a clause or an invariant (`FaultMixin.fault_step`):**

* the contract's answer where a sentence exists: api.md "Errors" (`AWS_ERROR_MAP` → `aws.*`,
  `detail {aws_error_code, operation}`, the generic `/v1` message; "Any other AWS error code …
  remains an unhandled 500" is the ONE documented bare 500 and is accepted as such), the agent delete
  (AccessDenied with the runtime present → 403, row kept; already gone → 200, `runtime` skipped),
  agents.md §4.2 / §4.3 (a first deploy / cold re-publish that fails → `failed`; a failed update
  keeps the live version unless the failure is inside `deploy`), api.md END SESSION
  (NotFound → `already_ended: true`; a conflict → 409, `ended_at` untouched), assistant-turns.md §4
  / §8.2 (`chat_stream` never raises mid-stream — the terminal `error` keeps the partial answer,
  `{message}` verbatim for a non-AppError), evaluation-engine.md (a transient is
  replayed on the SAME pre-assigned session; an errored scenario is one error record per
  evaluator and a completed-with-errors run; only every scenario failing fails the run),
  memory-backend.md "Error codes" + `routers/memory._guard` (429 / 5xx → 503, transport → 502,
  404 → 404; nothing removed on a failed delete), handler.py `RetryableError`, the KB delete (every KB
  storage step best-effort, the pending ones to a `kb_cleanup` job named in the response);
* **no half-written row** — the per-table digest before / after the faulted step must differ only
  in the tables the contract's failure state names (`Outcome.writes`: the Job / Deployment /
  Agent of a failed stage, a turn's three tables, a run's two, the memory index for an applied
  op) — anything else is a `HalfWrite`; the own-id ledger scan and the world's extra scans
  (`scan_memory_index`) after every step;
* the **terminal state** — a bounded wait that is a join on the driver (never a sleep): the
  turn's thread, `producer.wait_finished`, the run's `wait_terminal`; the entity is at the planned
  node (a disagreement between `fault_dst` and the observed state is itself a finding);
* the **envelope** — `{code, message, detail}` on every HTTP failure; an exception that escapes
  the handlers (TestClient re-raises it) is an `EnvelopeViolation` unless it is the documented
  unhandled 500; no raw seam text in an envelope (`LeakedSeamText`: the IAM sentence, a role ARN,
  an OpenSearch `root_cause`, botocore's framing — `opensearch_error_handler`'s own rule);
* the **recovery path converges** — `execute_deploy_job` on the terminal job is inert and the
  row stays; a job a process death left `running` is adopted by the resume and ends
  `active` / `succeeded` with every stage `succeeded` / `skipped`; a reattach after a faulted turn
  replays the persisted log to the same terminal frame; the extractor's redelivery (the same event
  again, seam healthy) leaves a clean index with the op applied.

A fault at an edge for which NO sentence names the outcome (the partial frame, the `REJECTED`
body, the stale empty read) is still driven: the observed behaviour goes into
`Outcome.observation`, `LAUNCHPAD_FAULT_REPORT=<path.jsonl>` writes every walk's observations,
for whoever reads the run to classify.

**The walks (`faults.random_fault_walk`, `test_graph_fault_walks_<graph>.py`).** The route is the
§6.8 uniform random walk; 1–3 of its steps carry a shape. The slots are drawn among the steps of
the UNFAULTED route at which a shape could be served — transition edges first (a refusal's seam
is never reached) — so a graph with one seam still faults it; a slot the diverged route cannot
serve moves to the next step that can. After a faulted step the walk continues from `fault_dst`.
Deterministic in `(graph, seed, family)`. A failure is shrunk over the planned nodes (faults
included — a faulted step is removed only inside a removed cycle) with the §6.8 shrinker
(`same_as`: the failing step token and the exception type), reported with its
text and `repro-hash`. Fixed shape: 4 seeds per graph, seed *i* walking family `FAMILIES[i]`
(four families per run; each graph file stays inside the per-file budget under
`-n auto`). **Off the default gate:** the
seeded walks — the per-graph `test_<graph>_fault_walk` cells and the cross fault walks of
`test_graph_fault_cross.py` — are collected but skipped by `make verify`; `make graph-faults`
(`LAUNCHPAD_FAULT_WALKS=1`) runs the fixed shape, `make graph-coverage` sets the same switch so
its report keeps counting them, and `make graph-soak` runs the full window below. What stays in
the gate is deterministic: the refusal-seam axis (`test_<graph>_refusal_seam_axis`), the
workspace stage injection, `test_clear_deployed_fault_probe`, the pinned
regressions, the `test_graph_fault_probes_*` files and the engine's own tests
(`test_fault_engine.py`, incl. the switch itself). Soak (`LAUNCHPAD_SOAK=1`, round `r` from `LAUNCHPAD_LOOP_ROUND`):
every family × 20 seeds per graph in the round's fresh window `[(r-1)·20, r·20)` — 180 walks per
graph. One family a graph has no seam for (the memory graph's `frame`, `conflict`) skips with the
reason.

**Pins keyed on the symptom.** The shrunk label of a fault walk varies with the random prefix
while the failing step and its oracle message are the finding, so `faults.KNOWN_SYMPTOMS` maps a
substring of the oracle's message (`"the failed extraction left a half-written pair"`, `"the
memory store's ledger row is GONE"`, …) to the finding's id: a walk (or an axis cell) that
hits it xfails with the id; the dedicated strict pin next to the graph's fault
file drives the minimal sequence through `fault_step` with `raises=<the symptom type>` — the
moment the fix lands the strict xfail fails loudly, the mark is deleted and the symptom's
`KNOWN_SYMPTOMS` line with it (the pin keeps its name and drives the same sequence as a plain
test). `faults.FINDINGS` is the append-only ledger
the loop-engine table counts (`graph_fault_walks`, `graph_fault_findings`).

**The refusal × seam-faulted axis (`test_<graph>_refusal_seam_axis`).** The matrix of §6.8 gains
a fault axis: every refusal edge of the five graphs is attempted — on the BFS prefix to its
source node — with the shape armed on EVERY seam of the world (`FaultMixin.
refusal_with_faulted_seams`): the refusal must answer as its contract says, write nothing (digest)
and never reach the seam (`seam_calls == []`; the chat world also proves the armed producer
script was never consumed). Where the contract's decision IS the seam's read — the memory record
delete reads the stored `store_id` / `actor_id` before its 404 (memory-backend.md `delete_record`)
— the fault's own envelope is the answer and nothing is removed. Three families in verify (`5xx`,
`timeout`, `access_denied`), all under soak.

**Cross-graph walks with the shared seam faulted (`test_graph_fault_cross.py`).** `agent × chat`
where the injected delete of the shared agent first meets a Runtime shape on `DeleteAgentRuntime`
(the family drawn from the seed and the round): the refused delete must be the mapped envelope
or the documented unhandled 500, write nothing, and the chat side keeps walking on the agent that
stayed; the plan's delete then lands clean on the next step and the §6.8 dangling scan runs after
every step.

**Recovery oracles, in one place.** (1) deploy: after a faulted stage, `execute_deploy_job` is
inert on the terminal job and `in_flight_deploy_job` is None; after the `interrupted` shape the
resume completes the job (the finalizer guards hold: nothing is written onto a deleted
row — the agent graph's `row_marked_deleted_mid_job` keeps that edge). (2) chat: the reattach
`GET …/turns/{n}/stream?from=0` after a faulted turn answers the same seq-stamped frames as the
POST streamed and ends on the terminal `error`; the base `reattach_open` edge is overridden in
the fault world to accept the turn's recorded terminal (`done` or `error`) — §8.3 names "the
terminal event", where the base graph model expects `done`. (3) memory: after a faulted extraction the
index scan is clean and the redelivery converges; the fault is once-only by design, so
the handler's own `_job(FAILED)` write succeeds.

### 6.10 The workspace permission contract, the workspace lifecycle graph and the validate-only release smoke

A workspace bootstrap can fail on a permission the host's role lacks, and the layers of
§1–§6.9 do not catch that: the backend suite stubs AWS (a denial exists only where a test
injects one) and `infra/tests/test_ec2_template.py` checks the host policy's SHAPE.
Three things write down the IAM contract between
`infra/ec2/launchpad-cn-ec2.yaml` and `workspace_bootstrap.STAGES`.

**The permission contract (hermetic, in `make verify`).** `app/services/workspace_permissions.py`
is the declarative manifest: one `Need(stage, service, action, resource, source, when, degrades,
implicit)` per IAM action a stage issues, derived by reading each `_stage_*` function and the
wrappers it calls (`source` names them), with the resource written the way the SERVICE
authorises the call — `{partition}` / `{region}` / `{account}` are the WORKSPACE's values, an
action without resource-level permissions is `*`, and a call that names no
resource (`describe_repositories(maxResults=1)`, `list_projects()`,
`list_roles(MaxItems=1)`) would be evaluated against the service's wildcard resource
(`repository/*`), which the scoped policy does not grant: the probes ask by name. A conditional call (`when`: an adopted
role whose trust document drifted, the hub-colocated memory stage) and a stage that DEGRADES on a
denial (`degrades`: registry defaults, memory, observability, policy) are marked so
the evaluator reports them apart. `tests/consistency/iam_policy_eval.py` renders the template's
instance role for a `(hub region, account, parameters)` triple — `!Sub` with the pseudo
parameters, `!If` over the template's `Conditions` from the parameter map (defaults, or the
`REQUIRED_PARAMETER_STAND_INS` for the three parameters without one), `AWS::NoValue` dropped
from lists — into
`Statement` rows and evaluates `(action, resource)` as IAM does for an identity policy without
conditions: explicit Deny → matching Allow (IAM globs; actions case-insensitive, resources not) →
implicit deny. Not modelled, on purpose: policy `Condition` blocks (the role has none),
boundaries, SCPs, resource policies, `AmazonSSMManagedInstanceCore`.
`tests/consistency/test_workspace_permissions.py` is the differential: hub region
`cn-northwest-1`, the stack's own region → every unconditional, resource-scoped need is allowed
(what `make bootstrap` relies on); the other region
`cn-north-1` under the default parameters → DENIED: ECR (the storage stage's by-name describe),
CodeBuild (the foreign-resource check, `UpdateProject`), Secrets Manager (AgentCore Identity's
secret, authorised against the caller), plus the conditional CloudTrail
channel — every one a statement whose resource ARN carries `${AWS::Region}` (the one SSM need,
the model-credential registry pass's `ssm:GetParameter`, is granted on `*` by the AWS-managed
`AmazonSSMManagedInstanceCore`, which the evaluator models too); the first call
IAM refuses there is the `validate-access` stage's ECR describe.
No parameter lifts this, because no parameter makes the host an administrator (a host that
is one makes the scoped role and the permissions boundary of the roles it
makes meaningless). One strict pin holds the other-region bootstrap under the default
parameters; it flips when the scoped statements are written for both regions. In the hub
region the probes ask by name (`describe_repositories(repositoryNames=[<repo>])` tolerating
`RepositoryNotFoundException`, `batch_get_projects(names=[…])`, `get_role` tolerating
`NoSuchEntity`), shapes the scoped statements grant, while the unfiltered shapes
(`ecr:DescribeRepositories` on `repository/*`, `codebuild:ListProjects` on `*`,
`iam:ListRoles`) stay denied and the manifest never lists them. `workspace_iam.ensure_role`
refreshes an adopted role's trust policy when it differs, and `IamAdoptWorkspaceRoles`
grants `iam:UpdateAssumeRolePolicy` on the three roles the bootstrap adopts, for a role that
carries the `launchpad:workspace` tag. Adding a stage call: add its `Need` (the manifest
asserts `STAGE_NEEDS` keys == `STAGE_ORDER`; a differential pins `_PROBES` ⊆ the
`validate-access` needs); the hub-region test fails on a need the policy cannot grant — widen
the template, never drop the need.

**The validate-only bootstrap mode and the release smoke (not in the gate).**
`POST /api/workspaces/{id}/bootstrap {"validate_only": true}` (api.md "Console Workspaces API —
bootstrap") runs the `validate-access` stage alone through the same job machinery
(`workspace_bootstrap.MODE_VALIDATE_ONLY`): nothing is provisioned, the row is handed back the
status it had, the job's terminal status is the verdict, and a later full run never carries the
probe's green stage forward (`tests/test_workspace_bootstrap_validate_only.py` pins all of it
hermetically, including the permission-denial shape and the resume across a probe).
`backend/scripts/e2e_workspace_region_smoke.py` (REAL AWS, deploy.md §8.1 "After each
host update") registers `smoke-<region>-<stamp>` in the hub's other region, runs the mode, waits
for the job and purges the workspace again: exit `0` = the host can provision there, `2` = denied
(what the scoped host role answers for the other region), `1` = anything else. The
console's workspace detail page offers the same probe as 「仅校验访问」/ "Validate access only"
(`v2-ws-validate-access`) next to 「运行初始化」.

**The workspace lifecycle graph (`tests/graph/graphs/workspace.yaml`, `test_graph_workspace.py`).**
The workspace graph: 18 nodes, 38 edges, 28 prime paths, 107 edge pairs; every edge cites
architecture.md "Workspaces — multi-account/multi-region environments" (the CN stage list, the
`validate-access` verdicts, "every stage records the identifiers it produced … as it goes", the
resume, the interrupted job, the conflict, the validate-only run, detach / purge) or api.md "Console
Workspaces API — bootstrap". The modelling choice
that makes the job walkable: a node per stage, `s_<stage>` = the job INTERRUPTED right before the
next stage (the shape a backend restart leaves — `running`, the next stage `running`, the row
`bootstrapping`), so every stage is one edge driven by the REAL `execute_bootstrap_job` over the
stateful fake AWS of `test_workspace_bootstrap.py` (create-then-list returns what was created, so
a resumed stage really adopts), and the resume path is walked between every pair of stages. The
other nodes: `registered` / `probed` (a validate-only job exists — the split that makes
`DELETE` answer 200 vs 409 `in_use`), `failed_early` (a permission denial at `validate-access`,
nothing recorded) / `failed_mid` (a foreign-bucket failure at `storage` after three stages — the
resume carries them forward, the purge's `resource_keys` names them), `ready`, `detached`,
`purged`. Oracles beyond the executor's: the WORKSPACE ROW digest (status + resource map; the
19 counted tables do not include `workspaces`), the fake's creation lists (nothing provisioned
twice across an interruption), and the secret oracle — a distinctive Global Bedrock API key value
must never appear in the job log, the job error, a stage detail or the row. Verify: 96 prime /
pair paths + 8 walks ≈ 55 s under `-n 8`; the two soak twins under `LAUNCHPAD_SOAK=1`.
`tests/conftest.py` sets `PRAGMA synchronous=OFF` per connection on the temp ledger: SQLite's
default `synchronous=FULL` fsyncs every commit and the bootstrap job commits per log line, so
a 13-stage path would take about 9 s instead of about 1.3 s (durability across an OS crash is
irrelevant there; journal mode untouched).

**The workspace fault world (`fault_seams_workspace.WorkspaceFaults`,
`test_graph_fault_walks_workspace.py`).** Four injections per stage, each a
`faults.FAMILIES` family served at the stage's seam — the first AWS call the stage issues (`ecr
DescribeRepositories` for `validate-access`, `iam CreateRole`, the Identity provider read / create,
`s3 CreateBucket` / `ecr CreateRepository`, `codebuild CreateProject`, `CreateGateway`, the xray /
logs calls of the degrading stages) or the service-level stub (the registry default import): **AccessDenied** (armed for the whole step so `retry_access_denied`'s
propagation retry sees it again) plus the **AssumeRole failure** variant (`at` suffix
`/assume_role`: the same `ClientError` with `operation_name == "AssumeRole"`, served at the
stage's first signed call — `sts:GetCallerIdentity` for `validate-access`); **region-unsupported**
(the family `region_unsupported`: botocore `UnknownServiceError` — `ws_unknown_service` —,
`UnrecognizedClientException` — `_REGION_UNSUPPORTED_CODES`; the
`EndpointConnectionError` shape `ws_endpoint_unreachable` is served in the transport `timeout`
family instead); **interruption mid-stage** (the
`interrupted` family's `process_death`, fired AFTER the write for a create call — the process died
once the resource existed, so the resume must adopt, not re-create); and the transient classes
(`5xx`, `throttle`, `timeout`). `fault_dst == edge.dst` for every stage edge: the step fails,
proves the failure oracles, heals the seam, resumes and reaches the planned node (the recovery
converges — the walk continues as if the edge had succeeded). Oracles: **stage status persisted**
(job `failed`, stage `failed` with a detail that names the error — for `validate-access` the
stage's own sentence; a degrading stage `succeeded` with `unavailable · <code>` / `defaults not
imported (<class>)` and the job went on; an interrupted job `running` with the stage `running`);
**no half-recorded resource ids** (the map after a failure equals the map the previous stage left
— `registry` may hold its identifier before the best-effort import; after the resume no fake
resource was created twice); **job resumable** (`POST …/bootstrap` 202 again, the succeeded stages
carried forward); **no secret in the error text**. Three test shapes: the seeded fault walks
(`faults.params()`), the refusal × seam-faulted axis (every fake method armed — a workspace
refusal is decided on the ledger) and the per-stage **injection matrix** (one canonical edge per
stage × {access_denied, region_unsupported, interrupted, 5xx} × the stage's seams — 95 cells,
deterministic, in verify).
