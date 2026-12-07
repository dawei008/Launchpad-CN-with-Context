# UI combination suites

Three Playwright suites that look for **interaction** bugs — what single-control tests
 cannot see — on a live Launchpad-CN console. They are **not** part of `make verify`;
their generators and spec tables are (`node --test cn/combinations/*.unit.test.ts`, the
"e2e · combination generators" section of `scripts/verify.sh`).

| file | what |
|---|---|
| `pairwise.ts` | all-pairs generator (greedy AETG, seeded, constraint-aware: a pair counts only when some legal full row contains it) + `fullProductSize` |
| `wizard-domains.ts` | AgentWizard / TaskWizard option domains, structural constraints ("na" = the wizard does not show it), the **oracle** (what the wizard must block / explain, what `POST /api/agents` / `POST /api/eval/runs` must answer), and `AGENT_API_PROBES` (rows the wizard cannot build, the capability matrix must refuse) |
| `page-factors.ts` | control factors of six list pages (tasks `?tab=all`, data center, scorecard `?view=agent`, agents, registry, users) derived from the source, their constraints and the URL params each row promises |
| `walk-model.ts` | the random walk's click policy (destructive only on `e2ecombo-` fixture rows, never sign-out / deploy / install), effect detection, URL ↔ page rules |
| `w1-agent-pairwise.spec.ts` | step 1a: drives the AgentWizard for every row; live deploys capped (`E2E_COMBO_LIVE_CAP`, default 6, the 4 anchor fixtures first); every other accepted row is **replayed under a reserved preset name** so the server validates the exact spec the wizard sent (409 `agent.name_reserved` = passes, 422 = refused) and nothing deploys; blocked rows are replayed from the method's captured base spec |
| `w2-task-pairwise.spec.ts` | step 1b: TaskWizard rows against the `e2ecombo-fx-harness` fixture (3 sessions, two datasets, a CloudWatch service); runs are real, stopped + deleted immediately beyond `E2E_COMBO_KEEP_RUNS` |
| `p1-page-pairwise.spec.ts` | step 2: filters × paging × tabs × selection × role × visibility mode; rows == API (same role's cookie), paging without drops / repeats, promised URL params + reload |
| `r1-random-walk.spec.ts` | step 3: seeded random walk, `E2E_COMBO_WALK_RUNS` × `E2E_COMBO_WALK_STEPS` per module (tasks, agents, memory) per role; invariants: no page / console error, effect ≤ 5 s, URL ↔ page, recoverable, list totals == API |
| `w9-cleanup.spec.ts` | deletes every `e2ecombo-*` fixture and the member, restores the visibility mode, verifies |

## Running

```bash
cd tests/e2e && npm install
export LAUNCHPAD_E2E_BASE_URL="https://<host>:8443"
export E2E_COMBO_OUT="<a directory for the evidence>"
# in-process only — never on disk, never in a screenshot
export LAUNCHPAD_E2E_PASSWORD="$(aws ssm get-parameter --name <that-environment's-admin-password-parameter> \
  --with-decryption --query Parameter.Value --output text --profile cn-northwest-1 --region cn-northwest-1)"
npx playwright test -c combinations.config.ts cn/combinations/w1-agent-pairwise.spec.ts
npx playwright test -c combinations.config.ts cn/combinations/w2-task-pairwise.spec.ts
npx playwright test -c combinations.config.ts cn/combinations/p1-page-pairwise.spec.ts   # E2E_COMBO_PAGES=agents,users to narrow
npx playwright test -c combinations.config.ts cn/combinations/r1-random-walk.spec.ts     # E2E_COMBO_WALK_RUNS / E2E_COMBO_WALK_STEPS / E2E_COMBO_WALK_ROLES
npx playwright test -c combinations.config.ts cn/combinations/w9-cleanup.spec.ts
```

The member fixture is an account at the identity provider, opened before the run (the
identity stack's `add-user` action) and named by `LAUNCHPAD_E2E_MEMBER_EMAIL` /
`LAUNCHPAD_E2E_MEMBER_PASSWORD`: it signs in there in the session's own page, the admin
approves its console account (`lib.ensureMember`, `../sso.ts`), and the cleanup deletes the
console account only. Evidence goes to
`E2E_COMBO_OUT` (required — the suites stop when it is not set): `evidence/results.jsonl`
(one row per combination: verdict, class DEAD / BROKEN / INCONSISTENT / UX / FLAKY, the
combination, expected vs observed, a reproducible `repro` with the seed), `evidence/*-plan.json`
(pairs generated vs full product), `screenshots/`. Request / response bodies pass `redact()`.

Reproduce one row: the same `E2E_COMBO_SEED` regenerates the same rows in the same order; a
random-walk failure names its seed and step list (`walk-<module>-<role>-run<n>.json`).
