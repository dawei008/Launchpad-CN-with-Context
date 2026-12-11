# Run book — the twelve acceptance items on one deployment

How to run the acceptance of a COA deployment made from this repository: its own test data, one
command for a round, and what each of the twelve items judges. Commands are run from `coa/e2e-cn/`
on the operator's machine (the one that reaches the entry over the internet), not on the build host.

**Status: all twelve items have passed against a deployed environment in one run (35 minutes),**
and so has the teardown of a run. §9 says what holds on a deployment and what
has never been run (`fixtures.py delete`).

**The nine browser-driven items (2 to 9 and 12) are driven at the Launchpad console**, where the
data pages are (`launchpad/frontend/src/coa`): sign-in is the console's
unified sign-in, the checks that call COA's API beside a page are made by the signed-in page with
the console's session (the browser holds no token; the console's back end does), the current data
domain is chosen in the console's shell. All nine have been walked, with the runner as it is, on one
machine against a real Keycloak, the real console (backend and built frontend) and a stand-in for
COA's entry (§10). What that walk cannot show, and only the deployment can, is listed in §9.

Every result is **pass**, **fail** or **not-run** (with the reason). A part that was skipped makes
the whole item not-run, never pass.

## 1. What a round needs

`P` is the operator's AWS profile; the other names are those of the deployment variable file
(`integration/deploy/env.example.env`, filled in outside the checkout, see `docs/deployment-guide/`).

| Needed | Where it comes from | Given to the runner as |
|---|---|---|
| The deployment's names | `SCL_PREFIX`, `LPCOA_COA_ENV`, `LPCOA_REGION` | `--prefix`, `--env`, `--region` (no defaults; a frozen environment is refused) |
| The COA entry | `LPCOA_ENTRY_ORIGIN` (`https://<SCL_ENTRY_IP_ADDRESS>:8443`): the realm, the API and MCP for clients that are not a browser | `--base-url` |
| The console | `SCL_LAUNCHPAD_ORIGIN` (`https://<LPCOA_CONSOLE_IP_ADDRESS>:<port>`): where the data pages are and the browser goes | `--console-url` |
| The console's built-in administrator | `LPCOA_CONSOLE_ADMIN_USER` (always `local-admin`; `admin` is the first administrator below, a person); its password in the SSM parameter `LPCOA_CONSOLE_PASSWORD_PARAMETER` (name ends with `-<LPCOA_LAUNCHPAD_ENV>`); the workspace `LPCOA_CONSOLE_WORKSPACE_ID` | `--console-user`, `--console-password-parameter`, `--launchpad-env`, `--console-workspace`: it approves an account the console holds at its first sign-in. Without them an account that is still pending stops the item with that reason |
| The entry's CA | SSM parameter `/<prefix>/<env>/entry/ca-certificate`, saved as a file outside the checkout | `--ca-file` (the only authority trusted, for both addresses: the console's certificate is issued by it too; there is no "ignore" in a round) |
| First administrator | login name `SCL_IDP_ADMIN_USERNAME` (`admin`); its password | `E2E_ADMIN_USER`, `E2E_ADMIN_PASSWORD` (environment only, `read -rs`) |
| Realm | `platform`, fixed in the code | nothing |
| Query trace history | `SCL_QUERY_TRACE_HISTORY=true` at deploy time | nothing; item 6 fails on a deployment that has it off |
| Test data | §2, made once per deployment | `--fixtures <file>` |
| Evidence directory | any directory outside every git checkout, e.g. `$WORK/acceptance` | `--evidence-dir` (no default; a path inside a checkout is refused) |
| AWS access | profile `P`, administrator-equivalent | `--profile` |
| Item 1 | the output of `cdk diff` taken on the build host after the deployment (§6) | `--diff-log`, `--expect-stacks 16`, `--expected-change` |
| Item 7 | the id of the client a person's own MCP client signs in at: the deployment keeps it in the SSM parameter `/<prefix>/mcp-client-id` (the product's MCP proxy reads the same one). The entry's `runtime-config.json` does **not** name it: its `clientId` is the audience of the console's tokens, and the realm answers "Client not found" to it | read by the runner (`--profile`); `E2E_MCP_CLIENT_ID` instead, when there is no AWS access |
| Item 11 | the `coa` directory of a second checkout of the released commit, set up for tests (§6) | `--regression-repo` |
| This machine | Python 3.11+ with `playwright` (and its Chromium), `httpx`, `boto3`, `cryptography`, `mcp`; port 8443 of the entry reachable | — |

The first administrator's password: the deployment stores a **temporary** one
(`<prefix>-<env>-idp/initial-admin-password`) that must be replaced at the first sign-in and stops
working then. Whoever signs in first chooses the administrator's password. The environment's owner chooses
it and keeps it; the person running the first round is given it for that run.

- If a person has already signed in and chosen one: `E2E_ADMIN_PASSWORD` is that password.
- If nobody has: choose one (at least 12 characters), put it in `E2E_ADMIN_PASSWORD`, and add
  `--first-admin-login` to the first run. The runner reads the temporary password itself (it is not
  printed), signs in with it and chooses yours. Every later run is without the flag.

```bash
export E2E_ADMIN_USER=admin
read -rs E2E_ADMIN_PASSWORD && export E2E_ADMIN_PASSWORD
aws --profile P --region R ssm get-parameter --name /PFX/ENV/entry/ca-certificate \
  --query Parameter.Value --output text > "$WORK/entry-ca.pem"      # a public certificate, not a secret
openssl x509 -in "$WORK/entry-ca.pem" -noout -fingerprint -sha256    # compare with the identity stack's output
```

A person who signs in to the console through the realm for the first time is a pending member
until the console's built-in administrator approves the account. That holds for the first
administrator and for the user of item 9. The runner does the approval itself when it is given
the built-in administrator (table above), through the console's own Users API, and records it
("approved by the built-in administrator"); the console-side acceptance (`integration/acceptance`)
has an item that does the same for the first administrator. The built-in administrator's name is
always given (`--console-user`); the scripts hold none, and the local walk takes it from the one
variable `CONSOLE_ADMIN` in `tests/console_local/walk.sh` (it follows what the harness starts the
console with). The built-in administrator itself cannot use the data pages: it has no account at
the realm, and the console answers its data requests 403.

The non-admin user of item 9 is made by the runner (`e2e-viewer-<run-id>@example.com`, no group,
through the deployment's own `<prefix>-<env>-idp-init` function) and deleted at teardown. Its
password is chosen by the runner and lives in that process only; running item 9 again gives the user
a new temporary password first.

## 2. Test data of the deployment (once; about 15–20 min, mostly the database)

```bash
T="--prefix PFX --env ENV --region R --profile P"
tools/fixtures.py create $T --output "$WORK/e2e-fixtures.json"             # rehearsal: prints what it would create
tools/fixtures.py create $T --output "$WORK/e2e-fixtures.json" --execute
tools/fixtures.py status $T --execute                                      # read-only: what exists, which namespaces are bound
```

| Created | Name | What it is |
|---|---|---|
| S3 bucket | `<prefix>-<env>-e2e-data-<account>` | CSV files of the two sample datasets and the loader's package. Four public-access blocks, default encryption, TLS-only policy. The name starts with `<prefix>-` because the serve role reads Glue data outside Lake Formation only from such buckets |
| Glue databases | `<prefix>_<env>_e2e_retail_en`, `<prefix>_<env>_e2e_retail_zh` | 3 tables each. The Chinese dataset is registered with pinyin table and column names, Chinese comments and Chinese values (see the note below) |
| CloudFormation stack | `<prefix>-<env>-e2e-jdbc` (`fixtures/jdbc/jdbc-postgres.yaml`) | the JDBC test database and what loads it |
| — RDS PostgreSQL | `<prefix>-<env>-e2e-pg` | `db.t4g.micro`, 20 GB gp3, encrypted, single-AZ, engine major 17 (`--postgres-version`), **not public**, in two private subnets of the deployment's VPC; its security group admits tcp/5432 from the VPC's address range only. No backups, no deletion protection, no final snapshot: invented data that can be loaded again |
| — two secrets | `<prefix>/<env>/e2e/pg-owner`, `<prefix>/<env>/e2e/jdbc-supply` | the database owner's login and the read-only login the JDBC source uses. **Both passwords are generated by Secrets Manager**; they never pass through this machine and are never printed. Named `<prefix>/…`, not `<prefix>-…`, because the serve runtime may read untagged `<prefix>-*` secrets |
| — loader function | `<prefix>-<env>-e2e-pg-loader` | runs in the VPC, reads the two secrets, loads `sample-data/jdbc-postgres`, creates the read-only login and counts the rows as that login (5 / 3 / 12) |

`create` writes the fixtures file (names, the database's address, the reader secret's ARN; no
credential). It holds the account id: keep it outside every checkout (the tool refuses otherwise).
`create` can be run again; what exists and carries the tool's tag is kept.

The loader needs a PostgreSQL client: five pure-Python files, pinned by version and hash in
`fixtures/jdbc/loader/requirements.txt`, downloaded by `pip` on this machine when the stack is first
created (`--pip-index-url <mirror>` if PyPI is not reachable; the hashes hold for any index).

Everything the tool creates carries the tag `coa-e2e-fixture-of=<prefix>-<env>`, and **`delete`
removes only what carries it**: the stack; the six tables it defined and each database when nothing
else is left in it; the objects under its own key prefixes and the bucket when it is then empty.

```bash
tools/fixtures.py delete $T              # rehearsal
tools/fixtures.py delete $T --execute    # refuses while a namespace is still bound to the data
```

Delete it before the deployment itself is destroyed: the database sits in the deployment's subnets,
and `destroy.sh` reports the stack as one the CDK app does not know. It costs one `db.t4g.micro`
while it exists; `create` again brings it back in about 15 minutes.

Binding. A namespace may catalog a Glue database, and use a credential secret, only when the
resource's tag `<prefix>:namespace` lists the namespace. The runner adds the namespace of its run to
that list when it has created it and takes it out at teardown; other entries stay, so a namespace
kept for another purpose (the one opened to agents) can use the same
data. A tag holds six namespaces. `tools/fixtures.py unbind $T --namespace-id <id> [--kind zh] --execute`
takes out one that no longer exists.

Chinese identifiers. Item 12 uses the pinyin definitions: the Tier 2 NL→SQL path aliases every
aggregate as `<function>_<column>` without quoting
(`packages/context-manager/src/coa_serve/tier2/nl_to_sql/aggregate_aliases.py`), so `SUM("金额")`
becomes `SUM("金额") AS sum_金额`, which Athena's parser refuses. The Chinese-named definitions
(`sample-data/glue-zh/tables.zh-names.json`) remain in the repository as the way to observe that
defect; the tool does not load them.

## 3. A round

```bash
D="--prefix PFX --env ENV --region R --profile P --base-url https://<ENTRY_IP>:8443 --ca-file $WORK/entry-ca.pem
   --console-url https://<CONSOLE_IP>:<port> --console-user local-admin --console-workspace <workspace id>
   --console-password-parameter <its SSM parameter, ending -LPENV> --launchpad-env LPENV
   --evidence-dir $WORK/acceptance --fixtures $WORK/e2e-fixtures.json"
I="--diff-log $WORK/cdk-diff.txt --expect-stacks 16 --regression-repo <second checkout>/coa"

python3 run.py $D $I --round                              # rehearsal: the plan, every step and its calls; nothing is called
python3 run.py $D $I --round --execute                    # first run ever: add --first-admin-login (§1)
```

Without `--execute` the runner opens no AWS session, sends nothing to the entry and starts no
browser. With it, before its first step, it asks the target which deployment it is
(`runtime-config.json`: environment name, region, the runtimes' names) and stops unless that is the
deployment named on the command line. Before the browser first opens it asks the console's address
whether the data pages can work there: the console's application at the root, and
`/runtime-config.json` naming this deployment's realm and COA's public client. If not, the nine
browser-driven items are not-run at once, with the reason.

Order of a round: **2, 3, [bind], 4, 5, 8, 6, 7, 9, 12, 10, 11, 1**. 5 before 8 (one induction may be
open at a time), 8 before 6 (item 6 needs a Tier 3 answer, which comes from the documents). Then the
namespaces, sources, bindings and the user of the run are deleted **if every item passed**
(`--teardown-after pass`, the default; `always`; `never`). A round that did not pass keeps them for
triage, and the summary lists them under `left_behind`.

```bash
python3 run.py $D --run-id <id> --items 6 --execute       # one item again, in the same run (any of 1..12, in the order given)
python3 run.py $D --run-id <id> --drop glue --items 4 --execute   # delete the source first, then scan from scratch
python3 run.py $D --run-id <id> --teardown                # rehearsal: names every namespace, source, tag and user it would delete
python3 run.py $D --run-id <id> --teardown --execute      # delete what the run created
python3 run.py $D --run-id <id> --summary                 # summary.json again from the results on disk
```

What a teardown deletes is what the run recorded as its own (`state.json` of the run directory),
and a namespace only when the deployment lists exactly one of that name and that one has the
recorded id: the pages find a namespace by its name, so a name that also leads elsewhere (a
second namespace of the name, another id under it, a longer name that contains it) refuses that
namespace, sources included, and the teardown fails saying which and why. A namespace listed
under neither its name nor its id is gone already. Bindings are taken out only for namespaces
that were deleted. It does not delete the accounts' member records in the console (they stay,
without an identity behind them), nor anything of another run.

The run id is made up when not given (`<date>-<time>`); the runner prints it. Names created in the
deployment are `e2e-<run-id>-*`. An item run again reads the namespace and source ids from
`<evidence-dir>/<run-id>/state.json`; a source or an accepted induction recorded there is reused,
not created twice. To start over, use a new run id.

Headed mode: `export E2E_HEADED=1` (needs a display; `xvfb-run -a -s "-screen 0 1600x1200x24"`).
Timeouts in seconds, for a slow run: `E2E_T_SCAN` (1800), `E2E_T_DOCS` (2400), `E2E_T_INDUCTION`
(2400), `E2E_T_ANSWER` (300), and `E2E_T_PAGE` (30): how long a page or an element may take to
appear where a step names no time of its own (each data page is fetched the first time it is
opened, which took more than five seconds from outside the region).

Measured on a deployed environment: the nine browser-driven items 27 minutes (item 2: 25 s, 3: 28 s,
4: 5.5 min, 5: 48 s, 8: 6 min, 6: 2.5 min, 7: 24 s, 9: about 1 min, 12: 9 min), item 10: 1.5 min,
item 11: 10.5 min, item 1: seconds.

## 4. The summary

`<evidence-dir>/<run-id>/summary.json`:

| Key | Meaning |
|---|---|
| `ok` | true only when every expected item passed (and no result outside them failed). `run.py` exits 0 only then |
| `not_run` | expected items that are not-run: no result, or a result that says a part was not executed |
| `items[]` | per item: `status`, `reason`, `outcome` ("pass on attempt 2 of 2"), `seconds` (the latest attempt), `evidence` (its directory, relative to `evidence_dir`), `attempt_times`, `highlights`, `recorded_not_judged` |
| `steps[]` | what the runner did beside the items: binding, the user of item 9, teardown — each with status and seconds |
| `left_behind` | what the run created and has not deleted |
| `deployment`, `base_url`, `evidence_dir`, `expected_items`, `generated` | what the summary is about |

Every run of an item is an **attempt** and is kept: screenshots, error text and a copy of the result
go to `itemNN/attempt-01/`, `attempt-02/`, …; `itemNN/result.json` is the latest attempt plus the
list of all. An attempt is on record from the moment it starts: one that is killed shows as "started
and did not finish", which is not a pass. Values stored without being judged are named under
`recorded_not_judged`; a check exists only for what is listed under `checks`.

Evidence stays outside the checkout. Account ids, tokens and the run's passwords are masked by the
scripts; the entry's address is not. Read the screenshots before publishing any of it.

## 5. What each item judges

| Item | What it does | Passes when | Notes |
|---|---|---|---|
| **1 Deployment** (read-only AWS) | lists the stacks `<prefix>-<env>-*`; reads the `cdk diff` log it is given | every stack `CREATE_COMPLETE` or `UPDATE_COMPLETE`, at least `--expect-stacks`; the log covers every stack, its two readings agree, and nothing differs that `--expected-change` does not name (a stack, or the resources of a stack: §6). Without a log: not-run | the test-data stack `<prefix>-<env>-e2e-jdbc` is not a stack of the deployment (no diff covers it): listed separately |
| **2 Sign-in** | opens the console, sees its sign-in page with the unified sign-in, signs in through `/idp/realms/platform/`, opens a data page | the form is served under the entry's realm path; the console's shell is shown; a data page renders inside it without a second form; COA's API answers the signed-in page through the console's address on its session alone; the browser holds no token (storage and the cookies a script can read) | sign-in is the console's, and the browser gets no token COA accepts: the console's back end holds the user's and puts it on what it forwards. The administrator signs in by login name; a temporary password is replaced on the way (§1); a pending console account is approved by the built-in administrator when given. The console starts in Chinese whatever the browser's language, so every browser context stores the reader's choice of English first (`console.language=en`) |
| **3 Namespace** | creates `e2e-<run-id>-ns` with the language option `E2E_NS_LANGUAGE` (default `en`) | the option is offered; the namespace is listed; its detail page shows it Active and in that language | — |
| **4 Scan** | registers the Glue source and the JDBC source; waits for scan and enrichment; opens a table; approves | for **each** source: registered, "Pending review" reached, at least one table, an AI-generated business description on a table, source approved. One source missing: not-run | the runner binds the namespace to the test data first (§2). The source wizard offers Glue, JDBC and Documents, and those are what is tested |
| **5 Model** | starts "Table to Ontology" over both sources, waits for the proposal, accepts | a proposal appears, lists classes, is accepted, and the Explorer names every class of it | — |
| **8 Documents** | uploads `sample-data/docs-en`, waits for preprocessing and extraction, runs and accepts "Unstructured (Lexical Graph)", asks the three document questions | upload and ingestion succeed, the proposal is accepted, at least one question is answered through Tier 3 with the expected facts | — |
| **6 Playground** | creates the metrics of `questions.json`, asks every `glue-en`, `jdbc-postgres` and `docs-en` question in a new chat each | one Glue **and** one JDBC question answered through Tier 1 or 2 with the reference figures, **and** one Tier 3 answer correct; **the query trace history answers for the namespace and holds a question just asked** | the trace history is judged because the deployment keeps a record of every query (`query_trace_history`). Read by the administrator's signed-in page the way the "Query history" page reads it (`listQueryTraces`, with the console's session) |
| **7 MCP** | an external client (`items/mcp_client.py`, official SDK, its own PKCE sign-in) connects to `/agentcore/mcp/` | initialize succeeds, tools are listed, and `describe_schema` names a class or `query` returns the reference figures | signs in with the password in use at that moment (the one chosen in item 2 on a first run), at the client the deployment names in `/<prefix>/mcp-client-id` (§1); not-run when nothing names it |
| **9 Permissions** | at the entry: API and AgentCore paths without and with an invalid token, `/idp/admin/` and the master realm; at the console's address: the data paths without a session; as the administrator's signed-in page: `system-health`, and a request without the data pages' header; then the user without any grant signs in to the console | 401/403 for every call without a token or a session; 404 for the admin paths; health ok for the whole and every component; the console refuses (403) a request that has the session but not the data pages' header; the non-admin's browser holds no token, does not see the namespace in a loaded list, is refused when opening it by address, gets 403/404 from the API and **403** to a valid namespace-creation request, **and gets no query trace of the administrator's namespace** | every call as a user is made by that user's signed-in page with the console's session. The user is made by the runner and its console account approved by the built-in administrator |
| **12 Chinese namespace** | creates `e2e-<run-id>-zh` with "Chinese (zh)", registers the Chinese Glue database, uploads `docs-zh`, runs and accepts both inductions, creates the metric, asks the `zh` questions | the chain completes, at least half of the required Chinese questions are answered correctly, and the query trace history holds a question just asked. Recorded, not judged: Tier 1 hits, the documents each retrieval answer cites, English fixed text inside generated Chinese | the runner binds the namespace between its creation and the scan. The console's own language is not what this item is about: it is driven in English like the others |
| **10 Security** (read-only AWS, one TCP probe) | reads buckets, the search domain, database instances, load balancers, security groups, public addresses, REST APIs, functions | four public-access blocks and no public policy on every `<prefix>-*` bucket; the search domain is VPC-only; database instances are not public and admit nothing from outside the VPC; exactly one internet-facing load balancer, listening on the entry's port only; nothing else open to the world; REST APIs are PRIVATE; no function opened by a URL or a policy; every read succeeded; from this machine only the entry's port answers | the test data is inside what it reads (bucket, database instance, loader function) and has to meet the same rules |
| **11 Regression** (local, no AWS) | in the second checkout: `scripts/cn-synth.sh <region> resource_prefix=… env=… query_trace_history=true`, then the unit tests of every project and `tests/unit` | the synth exits 0 with its partition proof, and both test runs pass. Without `--regression-repo`: not-run | The app has one form, for the China partition, and nothing selects another; what is judged is that the released code builds the deployment's own templates and passes its tests. AWS credentials and `SCL_*` / `E2E_*` variables are not handed to its commands |

Not judged by any item, and worth a look on the first round: the "Query history" page itself in a
browser (the checks read the same action the page reads, not the page), and the Chinese console
(the web app's own tests cover its texts). The page, its sidebar entry, the Playground's link to a
stored record and the data-domain switch on it are walked in a browser on one machine by the
console's own harness (`launchpad/tests/e2e/oidc-local/run.py queryhistory`), not against a deployment.

## 6. Inputs of items 1 and 11

**Item 1.** On the build host, in the checkout the deployment was made from, with the deployment
variables loaded exactly as for the deployment:

```bash
cd "$REPO/coa"
ENV="$LPCOA_COA_ENV"; REPO_ROOT=$PWD; CONTEXT=(--context "env=$ENV"); source scripts/lib/cdk-context.sh
UV_DEFAULT_INDEX="$SCL_BUNDLING_PIP_INDEX_URL" pnpm --filter coa-infra exec cdk diff --no-change-set "${CONTEXT[@]}" > cdk-diff.txt 2>&1
```

`--no-change-set` is required here. By default (`--change-set`) this CLI version creates a change set on every
stack that already exists, through the deploy role, to analyse replacements, and deletes it afterwards. The
change set is never executed, but that is a write to the deployed stacks, and this diff is taken after the
deployment, when all of them exist. With the option the diff compares templates only and reads.

No stack name and no `--all` (`--all` is not an option of `diff`; with no name it compares every
stack of the app). **The exit status says nothing
about differences**: with the CLI version of this repository it is 0 whether or not a stack
differs. Item 1 reads the log, never the status. Bring the file to the operator's machine as
`$WORK/cdk-diff.txt`.

What is expected to differ is named, and the reason is recorded with the run:
`--expected-change '<stack regex>'` lets a whole stack differ; `--expected-change '<stack regex>=<regex>'`
lets it differ only in lines that match the second regex. A line is compared as `<path> <logical id>`
when it is a resource, and as `<heading>: <type> <rest>` under any other heading. Anything else —
another resource, another line, a heading under which nothing could be read (a table of IAM
statements) — fails the item. Two cases are known, and both come back at every upgrade:

- the seed rows of the authorization stack are custom resources whose content holds the time of the
  synth;
- a stack whose resources did not change keeps the description it was created with, because
  CloudFormation does not update a stack for its description alone, and the description holds the
  version: after an upgrade such a stack differs in that one line, and will at every later
  version (until the description stops carrying the version, or the deployment forces it).

```bash
--expected-change '^PFX-ENV-authnz$=^Seed(Role|GroupMapping)-[A-Za-z-]+/Resource Seed[A-Za-z0-9]+$'
--expected-change '^PFX-ENV-(network|eni-warm|auth|storage|vkg)$=^Template: Description Description: \(SO0376\) - [A-Za-z ]+ - [a-z0-9-]+\. Version v1\.0\.8 to \(SO0376\) - [A-Za-z ]+ - [a-z0-9-]+\. Version v1\.0\.9$'
```

`cdk diff` leaves out changes it takes for non-ASCII characters that CloudFormation stored as "?"
("Omitted N changes because they are likely mangled non-ASCII characters"); a stack with only such
changes reads "There were no differences". Item 1 records these notices with the stack they follow
and does not judge them.

**Item 11.** A second checkout of the released commit (`SCL_EXPECT_COMMIT`), never the one a
deployment is made from (tests leave files behind, and the deploy script refuses a checkout that is
not clean): `mise exec -- make setup` in its `coa` directory (`docs/cn/interfaces/dev-setup.md`).
It can also be run by itself, on another machine, into the same run directory:

```bash
python3 items/item11_regression.py --repo <checkout>/coa --prefix PFX --env ENV --region R --run-id <id>
```

Items 1 and 10 have the same stand-alone form (`items/item01_deploy.py`, `items/item10_security.py`
with `--profile --region --prefix --env --run-id`); each regenerates `summary.json` when it ends.

## 7. Web ACL checks for an IP-literal origin (by hand, 20 min, after a round)

Not among the twelve. The API's web ACL keeps the common rule set, which blocks a body over 8 KB and,
per AWS's description, URLs with an IPv4 host in body, query or path, and paths over 1,024 bytes.
Whether the IP-literal origin trips any of this was read from code, not measured. A block looks the same everywhere: **HTTP 403 with
`{"message":"Forbidden"}` / `x-amzn-errortype: ForbiddenException`, for a signed-in administrator, on
a request that works with a smaller or different value.** Each check is done in the console with the
browser's network panel open; record status and request for each.

| # | Action | Expected | A web-ACL 403 here means |
|---|---|---|---|
| WAF-1 | Ontology → Explorer: open the list, one class, one property | 200 | IRIs in the query string are blocked — check that `graph_base_uri` was not set to the entry address |
| WAF-2 | Start an induction (item 5 does it): `POST …/induce` with `ontologyUriPrefix` in the body | 202 | a URL in the body is blocked although its host is a name |
| WAF-3 | Register the JDBC source with the database's **private IP** as host instead of its DNS name (delete it afterwards) | source created | a bare IP in the body is treated as a URL — the acceptance run uses the DNS name; record the defect |
| WAF-4 | Save one oversized edit: a table description of about 9,000 characters (then restore it) | 403 if the body-size rule is kept — the known 8 KB limit, an observation | — |
| WAF-5 | In the console, signed in as the administrator, from the browser's console panel: `fetch("/api/coa/data/namespaces/<NS>/graph/class?uri=http://10.0.0.1/x").then(r => r.status)` (the browser has no token to give `curl`; the request goes through the console's address), and the same with `uri=http://example.org/x` | first: 403 if `GenericRFI_QUERYARGUMENTS` is active; second: 200 or 404 from the application | shows whether the rule is active and that the IPv4 host triggers it |

## 8. Why the scripts behave as they do

- **A write must be answered before the page moves on.** A request whose browser navigates before the
  answer arrives is lost. The scripts wait for the API's answer to every write they trigger
  (`lib/ui.py` `api_write`) and record each in the item's result; a status outside 2xx, or no request
  at all, fails the step. When doing a step by hand, wait for the request in the network panel.
- **A list read right after a navigation can be empty**, and a grid that has just received its data
  shows a "-" row for a moment. The scripts wait for the list request itself and accept "empty" only
  when that answer and any count the page shows agree (`goto_listing`, `wait_table_loaded`). Every
  list read is recorded with `api_response_seen`; when it is false for item 9, the item is not-run.
- **A description already in the catalog is kept as authoritative** ("Source catalog"); only a table
  without one gets an "AI-generated" description. That is why `products` and the PostgreSQL table
  `warehouses` carry no comments, and why item 4 requires an AI-generated description per source.
- **The Playground's current namespace lives in page memory.** The script selects the run's
  namespace after opening the page, refuses to ask if the switcher shows another, and compares the
  namespace id in the Rationale panel of every answer.
- **Tier 1 needs a metric, and up to five minutes.** Items 6 and 12 create the metrics of
  `questions.json` first. A metric that cannot be created is an observation; its question falls
  through to Tier 2, which satisfies the item. A metric just created is usually not matched yet:
  serve keeps a namespace's metrics in memory and reads them again at most every 300 seconds
  (`SERVE_TIER1_LOOKUP_TTL_S`), so in a round the metric questions are answered through Tier 2
  ("Tier 1 hit: no"). `--items 6` a few minutes later shows the Tier 1 answers, and puts Tier 1
  records into the query trace history. The memory is that of one runtime session: somebody
  else's first question, in a session of their own, is matched at once.
- **Lambda function URLs in Ningxia (item 10).** `lambda:ListFunctionUrlConfigs` does not exist in
  cn-northwest-1: every call is refused with "Unable to determine service/operation name to be
  authorized". Item 10 makes a control call on a name that does not exist; when the control gets that
  refusal, the item records "the function-URL API is not available in this region" as its own check
  and judges the functions' resource policies instead.
- **Item 9 judges the product's own health report** and sends a valid namespace-creation request as
  the non-admin, accepting only 403. If the API ever creates the namespace, the check fails and the
  probe archives and deletes it.
- **A result that does not pass counts against the run even outside a named subset** (`--expect`).

The scripts' own tests run without a deployment, with the system interpreter:
`python3 -m pytest e2e-cn/tests -q` (about 4 minutes; `test_run_round.py` is the whole round on
stand-ins). The repository's light gate runs them (`make verify-light`, section `integration`) and
`coa-lint` runs `ruff check e2e-cn`. The stand-ins are hand-written: an item's flow is held against
the console only as far as its stand-in follows the console, so a change of the console's pages
that an item walks changes the stand-in in the same commit. The walk on the real console and
Keycloak (§10), the one place the browser-driven items meet the console itself, is a step of the
whole gate (`lp-verify`, `tests/console_local/gate.sh`). Outside every gate:
`python3 e2e-cn/tests/run_mutations.py` (about 15 minutes; `judge evidence flows gather session`
alone about two), which confirms the rules are held by tests. `tools/keycloak_local.sh` reruns the
realm's sign-in form and the external MCP client's flow against the real Keycloak image on loopback
(no console in it): useful when a sign-in step fails and the question is "script or deployment".

## 9. What holds on a deployment, and what is not verified

1. Run against a deployed environment: `fixtures.py create`, all twelve items, the
   first administrator's first sign-in at the realm's form on the entry (`lib/oidc.py` `pkce_login`,
   with the forced password change), and the teardown of a run: five sources, two
   namespaces (archived, deleted, gone from the list), their ids out of the three binding tags,
   the run's user, in under 6 minutes; the namespaces of another run, their grants
   and the wiring read back unchanged, and the query records of the deleted namespaces
   gone with them. **Never run anywhere real: `fixtures.py delete`, `unbind` by hand.**
2. The test-data stack creates in about 8 minutes: engine `17` becomes 17.9,
   `db.t4g.micro` is offered in Ningxia, the loader reaches the database over TLS and counts the
   rows as the read-only login. In its template a
   description with a comma, unquoted inside a flow mapping, is a key without a value
   (`tests/test_fixtures.py` reads the template for that).
3. Finding the private subnets by the tag `aws-cdk:subnet-type=Private` works on the deployed VPC.
4. What holds for the nine browser-driven items: the console's sign-in through the realm;
   the first administrator (login name `admin`) filed in the console under `admin@platform.invalid`;
   the built-in administrator's password read from its parameter and a pending account approved
   with it (the workspace id is `default`); the console's host forwarding the data requests to the
   entry on the session alone, and the entry accepting them; the browser holding no token; binding
   a namespace to the test data; scans with AI descriptions, both inductions, answers through
   Tiers 1, 2 and 3, the external MCP client; every page object of `lib/ui.py`.
5. Where a deployment differs from a stand-in: a data page can still be loading after five
   seconds, so an expectation that names no time waits `E2E_T_PAGE`; a user
   without any grant is refused the namespace **list** itself (403 from the API's authorizer, "not
   authorized … with an explicit deny"), and the page then has
   no main region to read; the entry's `clientId` is not the MCP client's (§1).
6. The query trace history: every question an item asks is in the list when the item reads it,
   and the list and the detail of every record agree. The user without a grant is
   answered `AccessDeniedError` (403) for another's namespace. The console's "Query history"
   pages were seen on the deployment: the entry under "data semantics", the list of the chosen
   domain, the link from an answer to its record. Who sees what held there too: a maintainer of the domain lists everybody's queries;
   another member gets no list (the page says so) and opens only records of their own.
7. Item 11 on a second checkout of the released commit: 631 seconds (synth 12 with a warm bundling
   cache, the projects' unit tests 493, `tests/unit` 126); `mise exec -- make setup` took about a
   minute with warm caches.
8. The entry serves no web application (its root is a notice and a page address answers 404;
   the downloads, the API and the MCP endpoint are there): the nine browser-driven items are
   at the console.
9. Two namespace ids in one binding tag work (a run binds its namespaces beside the
   ones kept from another round, and both scan). Not exercised: a scan that fails,
   an induction that is refused.

## 10. The local console: walking the browser-driven items without a deployment

`tests/console_local/` brings up, on one machine: a real Keycloak (the platform's image, initialized
by `coa/idp/init`), the real Launchpad backend and built frontend behind nginx with TLS, and
`fake_coa.py`, a stand-in for COA's entry that remembers what is created and lets scans, ingestions
and inductions "finish" two seconds later. It is the console's own sign-in harness
(`launchpad/tests/e2e/oidc-local`, unmodified, on its own ports), in which the console's site is
rendered by the host's own scripts: `/runtime-config.json`, and `/api/coa/data/`, `/api/coa/agentcore/serve/`
forwarded to the entry once the console's back end has vouched for the session, are what a host
would serve. `fake_coa.py` takes the place of the
harness's own stand-in behind the entry, the entry also answers `/runtime-config.json`, and the
console's site gets one location of its own, `/_e2e_uploads/`, where the stand-in tells the pages to
put uploaded documents (in a deployment: presigned S3 addresses, which the pages' policy allows).

```bash
(cd launchpad/frontend && npm ci && npx vite build)         # once; the merged console
(cd launchpad/backend && uv sync --frozen)                    # once
docker build -t coa-idp-local-keycloak:local coa/idp/keycloak    # once
coa/e2e-cn/tests/console_local/env.sh up                      # about 25 s; prints the addresses
coa/e2e-cn/tests/console_local/walk.sh                        # the nine items in round order, then teardown (about 10 min)
coa/e2e-cn/tests/console_local/walk.sh --run-id x --items 2,3,4   # any run.py arguments
coa/e2e-cn/tests/console_local/env.sh down                    # removes the two containers and the state
```

In the gate the same walk runs as `tests/console_local/gate.sh`, after `make verify` has built the
console: it builds the Keycloak image under a tag of its own, gives the run its own container names
and state directory (a suffix made for the run), takes one of the harness's ten port shifts that no
other run holds (a lock file per shift under `/tmp/coa-e2e-walk-locks`, every port checked free),
walks the nine items with teardown, then removes what it made and checks that nothing of it is left.
Without Docker or nginx it does not walk, says so and exits 77: the gate records the step as not run
and `lp-verify` as `skipped`, which is not a pass and keeps a release from being tagged.

What a walk exercises for real: the console's sign-in page and the realm's forms (including a
temporary password and the forced change), the pending account and its approval, the console's
back end holding the user's token and vouching for every data request (the stand-in accepts only a
token with the console's audience and client), the English setting, the shell and its data-domain bar, every page step
of the nine items through the console's own routing and the same-origin API paths, the external MCP
client's own sign-in, teardown through the pages. What it cannot: anything COA's services decide
(§9, 4). Every request the stand-in received is in `<state>/coa-requests.jsonl`, with `"unknown": true`
for a route it does not answer: the first place to look when a page shows nothing.

`tools/explore.py` prints a page's accessibility tree at the console's address (set
`E2E_CONSOLE_URL`): the way to check a selector against a build.
