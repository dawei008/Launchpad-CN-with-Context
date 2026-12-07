# Launchpad-CN end-to-end / UI tests

Playwright suite that drives the **deployed** Launchpad-CN console exactly as a user
would: login form, V2 wizard, Chat, Memory / Knowledge Bases / Registry /
Identity / Gateway / Observability pages. It creates real AgentCore resources (named
`e2ec-…`) through the product's own UI and HTTP API — it is therefore **not** part of
`make verify` and must never run in CI without a live target.

## Prerequisites

- Node ≥ 20 and the Playwright Chromium build (`npx playwright install chromium` once).
- Network reach to the console (`https://<host>:8443`, self-signed TLS is accepted).
- `zip` on PATH (the BYOC and skill cases build their upload bundles on the fly).
- The AWS CLI with read-only credentials. The caller fetches the console password from SSM
  with it, and some specs run read-only probes through it (`awsRead` in `cn/helpers.ts`).
  The one AWS write is the scenario's runtime-log export (below).

## Running

```bash
cd tests/e2e
npm install

export LAUNCHPAD_E2E_BASE_URL="https://<console-host>:8443"  # REQUIRED: there is no default target (cn/target.ts)
export LAUNCHPAD_E2E_ENV_NAME="<env>"                        # REQUIRED: the environment under test (its EnvName); credential names carry it
# Nothing is built in: name the model gateway an administrator registered there and two of its chat models
export LAUNCHPAD_E2E_MODEL_PROVIDER="<provider>"             # REQUIRED by the credential checks (cases 9, s00, api-smoke), e.g. litellm
export LAUNCHPAD_E2E_MODEL="<provider>.<model>"              # REQUIRED by the scenario suite, cases 40–49 / 98, the combination suite and the control crawl: the model they judge and deploy with
export LAUNCHPAD_E2E_MODEL_ALT="<provider>.<other model>"    # REQUIRED by the same suites: a second registered chat model
# No tool is built in either: name a target on the environment's gateway (e.g. the COA target) and what to ask it
export LAUNCHPAD_E2E_GATEWAY_TARGET="<target>"               # REQUIRED by the scenario and targeted suites: APPROVED in the Registry
export LAUNCHPAD_E2E_TOOL_QUESTION="<question>"              # REQUIRED with it: a question only that target's tools can answer (as the account the suite signs in as)
export LAUNCHPAD_E2E_TOOL_EXPECT="<text>"                    # REQUIRED with it: text of the tool's result the answer must contain
# Record once on this machine the host(s) the suites must never target; a base URL on one of them is refused:
export LAUNCHPAD_E2E_FROZEN_HOSTS="<host-that-must-not-be-touched>"
export LAUNCHPAD_E2E_USERNAME="local-admin"                  # the built-in administrator (the default; `admin` is a person at the identity provider)
export LAUNCHPAD_E2E_AWS_PROFILE="<profile>"                 # optional: the AWS CLI profile of the specs' read-only probes (default `cn-northwest-1`)
# fetch the password in-process; it is never written to disk, logs or screenshots
export LAUNCHPAD_E2E_PASSWORD="$(aws ssm get-parameter --name <that-environment's-admin-password-parameter> \
  --with-decryption --query Parameter.Value --output text \
  --profile cn-northwest-1 --region cn-northwest-1)"
# The second identity (cases 12, 14, 31; the scenario's member; the member fixture of the
# crawler and the combination suites). There is no self-registration: an operator opens an
# account AT THE IDENTITY PROVIDER before the run (the identity stack's `add-user` action,
# which sets a temporary password) and passes its address and that password here. The run
# signs in at the provider — replacing the temporary password when the provider insists —,
# the console answers "waiting for approval", and the built-in administrator approves the
# console account (cn/sso.ts). Cleanups delete the CONSOLE account only.
export LAUNCHPAD_E2E_MEMBER_EMAIL="<address of the account opened at the identity provider>"
export LAUNCHPAD_E2E_MEMBER_PASSWORD="<its current password — in-process, never on disk>"

bash cn/api-smoke.sh                 # read-only API smoke, ~5 s
npx playwright test                  # all cases, serial (deploy cases take 5–15 min each)
npx playwright test cn/02-*.spec.ts  # one case
E2E_REUSE=1 npx playwright test cn/06-*.spec.ts   # reuse an already-deployed e2ec-<case> agent
E2E_LIFECYCLE_PREFIX=<suffix> npx playwright test cn/17-*.spec.ts   # case 17 on the newest e2ec-<suffix>-… agent (default suffix: harness, the case-2 agent)
E2E_BOOTSTRAP_SUMMARY=/path/to/bootstrap.log npx playwright test cn/22-*.spec.ts
npx playwright show-report           # HTML report with per-case attachments (job logs, answers)
```

The `setup` project signs in once and stores the session as `.auth/state.json`
(git-ignored); every spec reuses it. Evidence screenshots land in
`docs/cn/evidence/default/` (`E2E_EVIDENCE_DIR` names another directory), a timestamped
ledger in `tests/e2e/.run/progress.md` (git-ignored, `E2E_LEDGER` overrides). Specs of one
run share a small JSON state (`.auth/e2e-state.json`: the member account of spec 31).

A full run: `npx playwright test cn/02-* cn/04-* cn/06-* cn/10-* cn/16-* cn/17-* cn/22-* cn/30-* cn/31-*`
(agents, serial),
then `npx playwright test cn/99-* cn/99b-*` (cleanup; `E2E_KEEP` defaults to `none` — the run keeps nothing of its own).
Follow-up runs reuse the deployed agents:
`E2E_REUSE=1 E2E_A2A_SOFT=1 npx playwright test cn/16-*` (record A's direct-chat outcome instead of asserting it and still
verify the consumer half — B's `ask_<A>` relaying the peer's failure text). Give each parallel/extra run its own
`PLAYWRIGHT_HTML_OUTPUT_DIR=playwright-report-<x>` and `--output test-results-<x>` so reports do not overwrite each other.

Each cleanup finds a run's data by its name prefix:

| cleanup | prefix it sweeps |
|---|---|
| `99-*` / `99b-*` | `E2E_PREFIX` (default `e2ec-`) |
| `98-eval-cleanup` | `evalrun-` and `evalrun_`, fixed |
| `cn/combinations/w9-cleanup.spec.ts` | `e2ecombo-`, fixed |
| the control crawl's teardown (`--fixtures=delete-only`) | `e2ecrawl-`, fixed |

Data under any other prefix is not theirs, and they leave it. To remove what a run created
under another `E2E_PREFIX`, run `E2E_PREFIX=<that prefix> npx playwright test cn/99-* cn/99b-*`.

## Cases

| spec | case | quantified assertion |
|---|---|---|
| `01-login-overview-nav` | 1 | nav features == `/api/capabilities` (no literal) in en + zh-CN; zh-CN: 0 visible raw i18n keys on every feature page |
| `02-harness-create-deploy-chat` | 2 | Harness (method B) deploy ≤ 15 min; streamed model text (non-echo/non-error); memory rail ≥ 1 event **without reload** |
| `04-byoc-create-deploy-chat` | 4 | BYOC answer is model text (no `[echo`); no `EndpointConnectionError` in the runtime log |
| `06-memory-longterm` | 6 | 2 facts → ≥ 2 long-term records ≤ 10 min → session 2 recalls 2/2 |
| `07-knowledge-base` + `78-kb-skill-agent` | 7 | ingestion ≤ 15 min, indexed docs == uploaded (2); top-1 hit = expected doc; agent calls `kb_search` and quotes it |
| `08-registry-skill` + `78-kb-skill-agent` | 8 | one A2A record per deployed agent; skill import → APPROVED; skill task completes without a MaxTokens error turn |
| `09-identity-provider` | 9 | `launchpad-<provider>-<env>` (the provider named by `LAUNCHPAD_E2E_MODEL_PROVIDER`) api_key ready (the environment named by `LAUNCHPAD_E2E_ENV_NAME`); custom OAuth2 provider create/delete 200, gone after delete |
| `10-observability` | 10 | sessions ≥ deployed agents; first trace of a new turn ≤ 120 s |
| `12-users` | 12 | member: no Users nav, `/api/users` 403, DELETE other's agent 403; admin sees all |
| `13-workspaces` | 13 | default `bootstrap_status == ready`; invalid role ARN → 4xx + visible UI error |
| `14-public-api` | 14 | the member's paired access credential → `/v1` invoke 200 with the same answer as Chat; no credential, an unknown one or the `X-Api-Key` header → 401; revoked → 401 |
| `15-builtin-tools` | 15 | Code Interpreter tool call visible; exact integers |
| `16-a2a` | 16 | A2A record approved + live card 200; agent B can mount A |
| `17-lifecycle` | 17 | version +1 after redeploy; runtime/role/log group/S3/A2A/memory records all gone (read-only AWS) |
| `18-error-paths` | 18 | invalid model → failed job + readable UI error; chat deleted agent → 404 + notice; wrong password → 401 + message |
| `19-gateway-admin` | 19 | new target's tool in `/api/tools`; gone after delete |
| `20-memory-admin` | 20 | memory page counts == Chat rail; delete one record → −1 |
| `21-chat-features` | 21 | END SESSION → new session id; New session; mid-stream reload → no hanging state |
| `22-ops-idempotency` | 22 | `/api/health` 200; `/api/capabilities` lists at least 12 features, among them `agents`, `chat`, `evaluation` and `optimization` (a floor, because a host may narrow `Settings.features`); bootstrap re-run summary all reused (`E2E_BOOTSTRAP_SUMMARY`) |
| `30-redeploy-failed-status` | 30 | failed redeploy (package) keeps the agent `active`, `last_deploy_failed` + `last_deploy_error`, Chat 200, amber `v2-agent-redeploy-failed-<name>` tag; a redeploy failing inside `deploy` → `failed` |
| `31-preset-observability` | 31 | preset entries carry `version/release/installed_release/last_job`; `GET /api/system-agents/eval-worker/jobs/<id>` admin 200 / member 403; exactly one `expense-report-writer` record, APPROVED when its detail shows an earlier approval |
| `99-cleanup` / `99b-cleanup-rest` | — | delete `e2ec-…` agents (except `E2E_KEEP`, default `none`), KBs, e2e registry + orphan A2A records, the member account(s); never the keepers, the sample skills or `eval-worker` |

`cn/api-smoke.sh` is the curl smoke that runs first. Its `/api/capabilities` probe passes when
the feature list equals, in the same order, one of three lists written into the script, and
it prints which one matched: ten features (`agents`, `chat`, `registry`, `memory`,
`knowledge_bases`, `identity`, `gateway`, `observability`, `workspaces`, `users`), those ten
plus `evaluation` and `optimization`, or those twelve plus `policy`. None of the three holds
`videos`, so a host that serves the default list of fourteen
(`docs/cn/interfaces/features.md`) fails the probe unless `LAUNCHPAD_E2E_FEATURES` is set.
When `LAUNCHPAD_E2E_FEATURES` is set (a JSON array, e.g. `'["agents","chat",…]'`) it is the
**only** accepted list. Name there the list the host is expected to serve: the default one
or a narrowed `Settings.features`.

## Evaluation campaign (cases 24–31, flows 1–11)

Run serially with the campaign's own prefix / evidence dir / ledger — `cn/eval-campaign.ts` holds the shared
helpers (eval-run poller, V2 dropdown + task-wizard drivers, read-only endpoint reader):

```bash
E2E_PREFIX=evalrun- E2E_EVIDENCE_DIR=eval E2E_LEDGER=../.run/eval/progress.md \
  npx playwright test cn/40-*.spec.ts cn/41-*.spec.ts cn/42-*.spec.ts cn/43-*.spec.ts cn/44-*.spec.ts \
                      cn/45-*.spec.ts cn/46-*.spec.ts cn/47-*.spec.ts cn/48-*.spec.ts
# flow 11 (rebuilds the worker runtime — run LAST, once), then the cleanup
E2E_PREFIX=evalrun- E2E_EVIDENCE_DIR=eval npx playwright test cn/49-*.spec.ts
E2E_PREFIX=evalrun- E2E_EVIDENCE_DIR=eval npx playwright test cn/98-eval-cleanup.spec.ts   # E2E_EVAL_KEEP_AGENT=1 keeps the smoke agent
```

| spec | case / flow | quantified assertion |
|---|---|---|
| `40-eval-smoke-agent` | precondition | Strands `zip_runtime` HTTP agent `evalrun-smoke-…` active ≤ 15 min and canary-eligible; 3 chat sessions, 0 error bubbles |
| `41-evaluators` | 24 / flow 1 | judge-model picker: `LAUNCHPAD_E2E_MODEL` is the default, `LAUNCHPAD_E2E_MODEL_ALT` is offered, one row per model of `/api/capabilities`, unavailable models greyed; custom judge created through the form → listed `custom` with the default model, detail level + scale; PUT succeeds; a throw-away twin on the second model: POST 201, DELETE succeeds → gone; `/evaluation?view=evaluators` redirects to the V2 evaluators list, which shows the judge; Lambda "Code" probe recorded |
| `42-dataset` | 25 / flow 2 | 3 scenarios (1 `expected_response`, 1 `assertions`, `expected_trajectory` on all); `sync-to-aws` → snapshot `ACTIVE` in the CN artifacts bucket; `publish-version` → versions `["1"]`; listed by `/datasets/cloud` |
| `43-batch-run` | 26 / flow 3 | dataset replay run `invoking → … → completed` ≤ 30 min with scores + explanations (run A); trace-window run (run B) as fallback; judge errors in a "completed" run are soft-failed and reported |
| `44-score-now` | 27 / flow 4 | `v2-obs-score-now` → 2 evaluators → results rendered without a run; API `evaluate` 200 with 2/2 scores; 6 evaluators → 422 |
| `45-online` | 28 / flow 6 | config `ENABLED` (100 %, 1 min, 2 evaluators); results ≤ 3 min after 2 chats; PAUSE → `DISABLED`, RESUME → `ENABLED`; session `online_scores`; DELETE → 404 |
| `46-insights` | 29 / flow 5 | `mode=insights` run completed with `insights` populated; `/v2/eval/insights` shows clusters |
| `47-recommendation` | 30 / flow 7 | recommendation on a completed run of the smoke agent (the GEPA option when the form shows a provider picker) `COMPLETED` with prompt + explanation; ACCEPT → redeploy job succeeds → version +1, system prompt replaced |
| `48-experiment-canary` | 31 / flows 8 + 9 | there is no configuration experiment: its deep links (`?mode=configuration`, `?view=detail&id=…`) land on the canary list, `/api/experiments` answers 404, and `gepa_lite` is among `/api/eval/recommendation-providers`; canary created through CanaryStart (champion, candidate prompt, evaluators + primary, hard UI expectations in `cn/canary-ui.ts`); spans of a live session carry `routing_experiment_variant_name`; canary setup creates `stable…`/`treat…` endpoints (read-only `list-agent-runtime-endpoints`), cleanup removes them |
| `49-worker-preset` | flow 11 | preset ACTIVE; REPAIR (`install` with an empty body, `{force:true}` when that changes nothing) → new runtime version; UNINSTALL → run answers 503 `evaluation.worker_missing` while SCORE NOW works; reinstall → `active` |
| `98-eval-cleanup` | — | deletes every `evalrun-`/`evalrun_` object through the product API (canaries → runs → online → datasets → evaluators → agents); read-only `list-agent-runtimes` shows no `evalrun` runtime |


## End-to-end SCENARIO storyline (`scenario.config.ts`)

The campaigns above test each module in isolation. `cn/scenario/` chains them into **one
business storyline** — an operator builds the "Octank HR assistant" and takes it from knowledge
→ tools → skills → build → use → observe → evaluate → improve → go live → lifecycle, every step
consuming the artefacts of the previous one.

`npm run scenario:list` enumerates its 27 tests in 13 files: the sign-in setup and 26 steps in
12 spec files.

```bash
cd tests/e2e && npm install
export LAUNCHPAD_E2E_BASE_URL="https://<host>:8443"
export LAUNCHPAD_E2E_PASSWORD="$(aws ssm get-parameter --name <that-environment's-admin-password-parameter> \
  --with-decryption --query Parameter.Value --output text --profile cn-northwest-1 --region cn-northwest-1)"
# plus the variables that "Running" marks REQUIRED by the scenario suite. cn/scenario/scn.ts reads the two
# models, the gateway target, the tool question and the expected text when it loads, so --list needs them too

npm run typecheck                                   # tsc over the whole e2e tree
npm run scenario:list                               # enumerate the steps (no environment needed)
npm run scenario                                    # the whole storyline, serial, ≈ 3 h
SCENARIO_RESUME_FROM=s07 npm run scenario           # resume: s00–s06 are skipped, their artefacts read back
npx playwright test -c scenario.config.ts cn/scenario/scenario-cleanup.spec.ts   # teardown, reverse order
```

Unless the environment sets them, the config sets `E2E_PREFIX=e2es-` (evaluators `e2es_`),
evidence `docs/cn/evidence/scenario/all/` (key screenshots are also copied to
`docs/cn/evidence/scenario/`) and ledger `tests/e2e/.run/scenario/progress.md`. Reports go to
`playwright-report-scenario/`.
Steps share `.auth/scenario-state.json` (git-ignored: agent ids, KB, dataset, run ids, versions,
the address and current password of the second identity). `playwright.config.ts` ignores
`cn/scenario/`, so the campaign runs never pick the storyline up.

**Runtime-log export before teardown.** `s10` and `scenario-cleanup` export every runtime log group of the
storyline agents (`/aws/bedrock-agentcore/runtimes/<runtime>-DEFAULT` and the canary `-stable<hash>` / `-treat<hash>` arms) to
the evidence bucket named by `SCENARIO_EVIDENCE_BUCKET` **before** the product's teardown deletes them: `s3://<bucket>/<head>/<run-id>/runtime-logs/<log-group>.jsonl`
(redacted JSON lines, `cn-northwest-1` profile — the only AWS write the suite makes outside the product API).
`<head>` is the leading `round-<n>` of `E2E_EVIDENCE_DIR` when that name starts with one, and `round-unknown` otherwise.
`SCENARIO_LOG_EXPORT=0` skips it; `SCENARIO_LOG_EXPORT_HOURS` (6) and `SCENARIO_LOG_EXPORT_MAX_MB` (20, a `TRUNCATED` marker line
when hit) bound it; without `SCENARIO_EVIDENCE_BUCKET` the export is skipped and ledgered (there is no default bucket). The exported groups are ledgered and attached as
`runtime-logs-export.json`. Hermetic helpers are unit-tested with `npm run unit` (node:test, no AWS).

A step's ceiling is its `test.setTimeout`; a step without one runs under the config's 60 min.

| step | spec | what it chains | ceiling |
|---|---|---|---|
| s00 | `s00-preflight` | fresh-environment preconditions (at least 12 capabilities, among them `evaluation`, `optimization` and `policy`; workspace ready, provider ready, the run's gateway target APPROVED, the `eval-worker` preset, the seeded HR skill) + the member identity | 2 × 60 min |
| s01 | `s01-knowledge` | HR KB from two policy fixtures → ingest ≤ 15 min → top-1 retrieval hit | 30 min |
| s02 | `s02-tools` | the run's gateway target (`LAUNCHPAD_E2E_GATEWAY_TARGET`) APPROVED, in `/api/tools`, attachable | 60 min |
| s03 | `s03-skills` | approve the seeded `expense-report-writer` skill in the Registry (the record s04 mounts) | 10 min |
| s04 | `s04-build-agents` | payroll A2A specialist → Harness HR assistant (KB + gateway + skill + memory + Code Interpreter + A2A peer) → zip_runtime HR twin | 3 × 40 min |
| s05 | `s05-use` | 7 capability sessions, long-term recall, `/v1` with the member's access credential, twin sessions, member ownership boundary | 45 + 25 + 20 + 30 + 15 min |
| s06 | `s06-observe` | first-trace lag ≤ 120 s, sessions, session details, worker preset observability | 30 min |
| s07 | `s07-evaluate` | evaluators → dataset FROM SESSIONS → sync/publish → batch runs (both agents) → SCORE NOW → online → insights | 60 + 60 + 80 + 25 + 30 + 50 min |
| s08 | `s08-improve` | recommendation → ACCEPT → redeploy; configuration-experiment deep links land on the canary list and `/api/experiments` answers 404; Runtime canary → complete/rollback → cleanup | 60 + 5 + 90 min |
| s09 | `s09-go-live` | promoted versions on Chat + `/v1`, registry current, DEFAULT endpoint only, ops idempotency | 30 min |
| s10 | `s10-lifecycle` | edit → redeploy (version +1) → delete → runtime/role/log group/S3/memory/A2A gone | 45 min |
| — | `scenario-cleanup` | canaries → runs → online → datasets → evaluators → agents → KBs → records → member; read-only AWS shows no `e2es` residue | 60 min |

## Failure classification (ENV / TEST / PRODUCT)

The scripts do not label a failure. The person who runs the suite classifies every failed or skipped step from
its raw error text (ledger line, Playwright error, `run.errors`, API body), never from the symptom alone. The class
says what to do next.

| class | what it is | how it is recognised | what to do |
|---|---|---|---|
| **ENV** | an environment failure outside the product under test: an **upstream transient** from the model provider (the `UPSTREAM_TRANSIENT_RE` set in `cn/helpers.ts`: `internalServerException`, `ServiceUnavailable`, `Throttling`, "Try your request again", "too many requests", read timeouts, "timed out", HTTP 502–504), a **host update in progress** that overlaps the run, **tunnel / DNS / network** loss to the console | the raw error text matches the set, or the ledger's timestamps fall inside a known host-update / network window; the product itself answered correctly around it (status codes, `run.errors`, residue) | re-run the step (for the scenario, `SCENARIO_RESUME_FROM`) or repeat the chain; **twice in a row on the same spec → quarantine** (below) |
| **TEST** | a defect of the test code: wrong selection / state (a step needs a predecessor the run excluded), a stale or too-strict assertion, a missing wait, a miscount | the error is `scenario state '<key>' missing`, an assertion that contradicts the documented product contract, a blank screenshot, a miscount | fix the test before the next run; never make it pass by loosening an assertion |
| **PRODUCT** | anything else: a status code, state transition, residue, verdict shape or UI path that contradicts the documented contract | reproducible against the product API / console with the run's inputs; not explained by ENV or TEST | a product defect: report it with the run's inputs and the raw error text, and re-run the chain after the fix |

An ENV failure that the product reports correctly (`run.errors`, an error row, a 5xx relayed with its text) stays
ENV. A retry inside the product would be a resilience improvement, not a bug fix. When two classes seem to apply,
the raw error text decides. When the raw error text is missing, treat the failure as PRODUCT.

The scripts themselves act on an upstream transient in two places:

- `chatOnce` (`cn/helpers.ts`) retries a turn once, in the same session and after 10 s, when the turn ends in an error
  row whose text matches `UPSTREAM_TRANSIENT_RE`. It writes an `observation:` line to the ledger. It does not retry
  an error text that holds a policy denial, `forbidden` or a status 400 to 409. That text stays the turn's answer,
  so the spec's assertions see it.
- `s07c` checks the records of a completed batch run. Errored records are a soft miss, which adds an `observation`
  annotation and a `soft:` ledger line and does not fail the step, only when three conditions hold. Every errored
  record matches `UPSTREAM_TRANSIENT_RE`. At most one session errored, or at most 10 % of the records did. Every
  evaluator left at most one record unscored, or scored at least 90 % of its records. Otherwise an errored record
  fails the step.

**Quarantine.** List a spec that fails ENV twice in a row in [`cn/QUARANTINE.md`](cn/QUARANTINE.md) with its id, first /
last date, evidence link and an **exit criterion** (normally: passes in two consecutive runs after the mitigation that
addresses the transient). No script reads the list. A quarantined spec still runs, and its ENV failure counts as an
observation, not as a failure of the chain, until the spec meets its exit criterion.

## Control crawler — "every button works"

`frontend/src/v2/__inventory__/controls.json` is the committed inventory of every interactive
control the V2 console renders (generated by `frontend/scripts/control-inventory.mjs` from the
TSX; `control-inventory.test.ts` in `make verify` fails on drift — regenerate with
`node scripts/control-inventory.mjs --write`). `cn/controls/crawl.mjs` drives a **live** console
through that inventory: for every control × role it navigates to the page (+ `?view=` + fixture
id), asserts presence / role-correct absence, clicks, and waits ≤ 5 s for the inventory's effect
(an `/api` call on the route pattern, a URL change, a dialog by testId, or a DOM delta), recording
network and console / page errors. Destructive controls stop at their Confirm, which is cancelled;
direct mutations fire only on the crawler's own `e2ecrawl-` fixtures. Misses are classified DEAD /
BROKEN / MISLABELED / DISABLED-NO-HINT / ROLE-LEAK / FLAKY (see the report legend). Not part of
`make verify`.

```bash
export LAUNCHPAD_E2E_BASE_URL="https://<host>:8443"
export LAUNCHPAD_E2E_PASSWORD="$(aws ssm get-parameter --name <that-environment's-admin-password-parameter> \
  --with-decryption --query Parameter.Value --output text --profile cn-northwest-1 --region cn-northwest-1)"
export PLAYWRIGHT_MODULE=/path/to/node_modules/playwright     # default: tests/e2e/node_modules/playwright
export CRAWL_OUT_DIR=/tmp/controls-run CRAWL_SHOTS=/tmp/controls-run/shots

node cn/controls/crawl.mjs --fixtures=create --deploy --roles=admin,member   # full run (~2 h; agents/chat pages last so the harness deploy finishes)
node cn/controls/crawl.mjs --fixtures=keep --roles=admin --pages=/v2/eval/evaluators --limit=12   # smoke
node cn/controls/crawl.mjs --resume ...                                        # continue an interrupted run (JSONL)
node cn/controls/crawl.mjs --fixtures=delete-only                              # teardown sweep by the e2ecrawl- prefix (exit 1 if anything is left)
node cn/controls/report.mjs $CRAWL_OUT_DIR/crawl-<YYYYMMDD>.json              # → control-crawl-<date>.md next to the crawl JSON (--out=<dir> for another directory) + frontend/src/v2/__inventory__/crawl-<stamp>.json
```

Fixtures (all `e2ecrawl-` prefixed, deleted at the end of the run and verified by a prefix sweep):
one member account (the console account of `LAUNCHPAD_E2E_MEMBER_EMAIL` — it signs in at the
identity provider and is approved on the default workspace; recognised at teardown by that
address, not by the prefix; its password lives only in process memory), one dataset, one derived evaluator, one
knowledge base, one memory store, one announcement draft (never published), one MCP registry
record, and — with `--deploy` — one small Harness agent (otherwise the first active agent is
reused for the read-only agent controls). The password is never written: no storageState on
disk, every stored API body is redacted, and a screenshot is refused while a password field
holds text.
