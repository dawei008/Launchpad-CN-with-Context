# Interface: registry backend (implemented by LocalRegistryBackend)

The Python signatures are also copied in
`docs/cn/interfaces/features.md`; this file adds call sites, status semantics and
contract notes for whoever implements `RegistryBackend` (local
Registry on SQLite + FTS5).

**Implemented** by `backend/app/services/registry_local.py::LocalRegistryBackend`,
registered in `app/main.py::create_app` right after `init_db()` when `"registry"` is in
`Settings.features`. Records live in the `registry_records` ledger table
(workspace-scoped; unique index on `(workspace_id, name, record_version)`);
`registry_id = "local-<workspace_id>"` is written by both bootstraps
(`resources.registry_id`; no `registry_arn`).

## Where it lives

`backend/app/services/registry_backend.py` defines `RegistryBackend(Protocol)` plus
`set_backend(impl) / backend_or_none() / get_backend()`, `RegistryUnavailableError`
(409-free optional-capability 503), and a set of **pure, backend-independent**
descriptor/card builders (`build_a2a_card`, `build_a2a_descriptors`, `stored_a2a_card`,
`build_mcp_descriptors`, `build_skills_descriptors`, `derive_card_skills`,
`agent_card_diff`, `data_plane_invocations_url`, `ga_record_type`,
`platform_record_type`, `bump_minor_version`, `descriptor_fingerprint`, and the
`current_actor: ContextVar[str | None]` used for `decided_by`).

Records are returned in the platform contract: `recordId`, `name`, `description`,
`descriptorType` ∈ `A2A`/`MCP`/`AGENT_SKILLS`/`CUSTOM`, `status`, `statusReason`,
`recordVersion`, `descriptors`, `createdAt`, `updatedAt` — the shape every
`LocalRegistryBackend` method returns directly and `routers/registry._record_out` reads.

**State machine**:

| from \ action | submit | approve / publish | reject | disable |
|---|---|---|---|---|
| DRAFT | → PENDING_APPROVAL | 409 | 409 | 409 |
| PENDING_APPROVAL | 409 | → APPROVED | → REJECTED | 409 |
| APPROVED | 409 | 409 | 409 | → DEPRECATED |
| REJECTED | → PENDING_APPROVAL | → APPROVED | 409 | 409 |
| DEPRECATED (terminal) | 409 | 409 | 409 | 409 |

409 = `RegistryConflictError("registry.invalid_transition")` with
`detail = {record_id, from_status, to_status}`. `update_record` with new
`descriptors`/`record_version` resets any non-terminal record to DRAFT
(`statusReason = "updated — awaiting review"`); description-only edits keep status and
version; `update_record` on DEPRECATED → 409 `registry.record_deprecated`.
`decided_at`/`decided_by` are stamped from `registry_backend.current_actor` (set by the
`/action` route).

**Who may take each action.** `submit` is a member
operation (any member who can see the record). `approve`, `publish`, `reject` and `disable`
are an administrator's decision: `POST …/action` answers a member
`403 registry.approval_admin_only {action}` before the visibility check and any backend
call (no exists-but-hidden oracle), so the table above is never reached.
The platform paths that approve on their own —
`_approve_platform_target` / `_reconcile_platform_target` for shared-gateway targets
(bootstrap, `sync-defaults`, a platform-gateway import) and the sample-skill refresh — run as
the `system` actor. **Who may trigger an auto-approval:** host bootstrap (`services/bootstrap.ensure_registry_defaults`, the workspace
bootstrap job) and an administrator's `sync-defaults` / platform import
(`auto_approve=True`). A member's sync or platform import creates new target records and
only submits them as `system` (PENDING_APPROVAL, null creator kept), reconciles no existing
DRAFT/PENDING row — a
member can add targets to the platform gateway (Identity → gateway targets, perm
`identity.manage`), so a member-run import must not publish them. A later administrator
sync / import or bootstrap reconciles those rows to APPROVED; that run is the
administrator's explicit approval, and the rows sit in the 待审批 tab until then so an
administrator can also approve or reject each one. The responses carry `auto_approved`.
They adopt only a **platform** record — server URL
= the workspace's `gateway_url` AND no creator (`created_by` and `created_by_name` both
null; the platform paths create rows outside any creator stamp). A member-authored record
under a target's name, whatever its URL, is never reconciled and the import reports it as
`registry.name_held`. The console register / edit routes refuse the platform
gateway URL itself (normalised scheme/host/path) with `422
registry.platform_gateway_url_reserved`, for administrators too.
A member's content edit of an APPROVED record settles it into DRAFT, so it needs a
new submit and an administrator's approval. A stored record whose `decided_by` is a member
keeps its status.

## Methods — signature, return shape, caller

| method | return shape | called from |
|---|---|---|
| `find_record(ws, name, descriptor_type=None)` | `dict \| None` | deployer register stage; system skill registration (exact-name lookup) |
| `upsert_record(ws, *, name, description, descriptor_type, descriptors, record_version=None)` | `(record, created: bool)` — **`created=False` on a same-name match; never silently overwrite** | deployer register stage; `POST /api/registry/records`; skill import/reimport |
| `get_record(ws, record_id)` | full record incl. `descriptors` | `GET /api/registry/records/{record_id}` |
| `wait_record_settled(ws, record_id, timeout_s=60, sleeper=time.sleep)` | settled record | deployer register stage — **immediate `get_record`, no local CREATING state** |
| `list_records(ws, descriptor_type=None, status=None)` | `list[dict]` (every status) | `GET /api/registry/records` (publisher view); Overview tiles; `GET /api/registry/attachables` and the zip deployer read `APPROVED` only |
| `list_discoverable_records(ws, descriptor_type=None)` | `list[dict]` (APPROVED only, no `descriptors`) | `GET /api/registry/records/discoverable` — **raises `ValueError` on an unknown type → 422** |
| `update_record(ws, record_id, *, description=None, descriptors=None, record_version=None, read=None)` | updated record (`read`: the record as the caller read it; written since → 409 `registry.record_changed`) | `PUT /api/registry/records/{record_id}`; system skill roll-forward |
| `submit_record(ws, record_id, *, expected_version=None)` | updated record → PENDING_APPROVAL | `POST …/action {submit}`; deployer auto-submit |
| `set_record_status(ws, record_id, status, reason, *, expected_version=None, read=None)` | updated record | primitive behind approve/disable/reject |
| `approve_record(ws, record_id, *, expected_version=None)` | updated record → APPROVED | `POST …/action {approve\|publish}` |
| `disable_record(ws, record_id, *, expected_version=None)` | updated record → DEPRECATED (terminal; only delete remains) | `POST …/action {disable}` |
| `reject_record(ws, record_id, *, expected_version=None)` | updated record → REJECTED (recoverable) | `POST …/action {reject}` |
| `delete_record(ws, record_id)` | `None` — the row only. The ROUTE then sweeps the prefix the AGENT_SKILLS record named — the version its last content write uploaded, or the unversioned prefix `skills/<name>/` (`registry_console.delete_skill_objects`): current objects deleted (a versioned bucket keeps noncurrent versions for its lifecycle rules) unless another record or a live agent still references the prefix (`objects.kept_for` names them); best-effort (`objects.error` on an S3 failure, the delete still 200). A REFUSED object is such a failure: the sweep deletes through the one reporting deleter `services/s3_sweep.py` (`DeleteObjects` batches, `Errors[]` read), so a raised `DeleteObjects` or a key refused inside a 200 answers `objects_deleted: false` with the redacted code (`ClientError: AccessDenied (DeleteObjects)` / `1 of 1 objects refused (AccessDenied)`), never `true` with residue; the registration's orphan cleanup (`skill_ingest._delete_keys`) still never raises (the original failure wins) but logs the residue instead of swallowing it; the reimport's pre-upload sweep logs it and goes on | `DELETE /api/registry/records/{record_id}` → `{deleted, record_id, objects: {objects_deleted, prefix, kept_for?, error?}}` |
| `search_records(ws, query, max_results=20)` | `list[dict]` — hybrid: FTS5 prefix matches ranked by `rank`, then LIKE substring matches appended (de-duplicated, capped at `max_results`); every status of the workspace | `GET /api/registry/records/search?q=` — full-text search |

Every method takes the `WorkspaceContext` it targets first (`ws` above).

## Console list — status tabs and the pending badge

So that pending records are not overlooked among the others,
the publisher list (`/v2/registry`) is split by review state into four tabs with counts —
「待审批」 (PENDING_APPROVAL), 「已发布」 (APPROVED), 「草稿 / 已驳回」 (DRAFT + REJECTED) and
「全部」 (every status; DEPRECATED records are listed only here) — selected by the deep-linkable
`?status=pending|published|draft|all` query param. Without the param an administrator lands
on 「待审批」 while anything is pending, otherwise on 「全部」; a member always lands on 「全部」
and the member's 「待审批」 lists the pending records the member can see under the list's
visibility. The tab counts come from the list response itself (`GET /api/registry/records` is
unpaginated), so the page makes no extra request.

The sidebar's 「资产目录」 entry (`nav.registry`) carries the pending count for an administrator (hidden at 0,
never for a member) from `GET /api/registry/records/counts`
(`{pending, approved, draft, rejected, deprecated, total}`, MEMBER, the list's visibility —
`_visible_records` drops a hidden agent's A2A record for a filtering viewer). The route is
one `list_records` call counted in the router: the Protocol has no count primitive and the
isolation filter is by record id, so a grouped SQL count would bypass both; it skips the
per-record system projection and the payload the list route builds. The shell re-reads the
count on every route change and when a registry page reports a change
(`v2/registryPending.notifyRegistryChanged` after approve / reject / submit / disable /
delete / import) — no polling loop.

## Search / FTS fallback

`app/core/db.py::_migrate_registry_search_index` creates `registry_records_fts`
(FTS5, `unicode61`, columns `record_id UNINDEXED, name, description, search_text`) and
the triggers `registry_records_ai/_ad/_au`, backfilling once. When the SQLite build has
no FTS5 module the migration logs
`SQLite has no FTS5 module — registry search falls back to LIKE` and creates nothing;
`LocalRegistryBackend.fts_enabled` (= `fts_index_present(engine)`) is then `False` and
search runs the LIKE leg over `name`, `description`, `search_text` (the flattened
descriptor text `build_search_text` derives on every write).

### The route adds the records nearest in meaning

`search_records` is literal: a query that paraphrases a description matches nothing, and a
run of Chinese characters is one token (a skill described as
「把一句通知改写成‘青禾体’公文…」 is found by 「青禾体」 and not by 「改写公文」).
`GET /api/registry/records/search` goes through
`services/registry_search.py`:

- the backend's literal hits first, marked `match: "keyword"`;
- then, on the active embedding row (`embedding_backend`, the model memory and knowledge
  bases use), at most 10 other records the caller may see, ordered by cosine similarity of
  the query and each record's text (name, description, `build_search_text`), marked
  `match: "semantic"` with `score`. No threshold: what counts as near differs between
  embedding models, so the answer is an ordering with its figures;
- `mode` says which search answered: `semantic`, or `keyword` with `reason`
  `no_embedding_model` (nothing registered) / `embedding_unavailable` (the endpoint failed;
  its text is logged, never returned). The console prints exactly that and never calls a
  literal search 语义.

Record vectors are kept in the process, keyed by the embedding row and a digest of the text:
a record is embedded once, again after its text changed, and again after a restart. Nothing
is written to the ledger. Visibility is the list's (`_hidden_record_ids`): a hidden agent's
A2A record is found neither by its words nor by its meaning. The hermetic suite closes the
embedder (`tests/conftest.py::hermetic_registry_search`);
`tests/test_registry_semantic_search.py` puts a stand-in there.

## No backend registered

`registry_backend.get_backend()` raises `feature.unavailable` (503) only when the slot
is empty; it is filled at startup. The routes are in `routers/registry.py`, on top of
`services/registry_console.py`.

## How a node registers a backend

```python
from app.services import registry_backend
registry_backend.set_backend(LocalRegistryBackend(...))  # at app startup
```

The bootstrap CLI (`make bootstrap` → `scripts/bootstrap.py`) is **not** the API
process, so its slot starts empty: `services/bootstrap.py::ensure_registry_defaults`
brings the ledger up (`init_db()`) and installs `LocalRegistryBackend()` itself when
nothing is registered, then imports the default records (next section). The server
process registers the backend in `create_app`.

## Default records — bootstrap import and platform-owned approval

`registry_console.ensure_default_records(workspace, *, log=None)` is the local build's
gateway → MCP record import. The bootstraps call it as well as
`POST /api/registry/sync-defaults`, so the registry of a freshly bootstrapped environment
lists what its gateway offers:

| Trigger | Where | Behaviour |
|---|---|---|
| Hub bootstrap | `services/bootstrap.py::run_bootstrap` — last step, after the gateway, through `ensure_registry_defaults` | best-effort: a failure (gateway not answering yet, S3 denied) is reported in the summary's `registry.defaults.unavailable_reason` and printed with the `sync-defaults` hint; the bootstrap still succeeds |
| Workspace bootstrap | `workspace_bootstrap.py::_stage_registry` — after recording `registry_id` | same degrade: the stage stays green, detail ends `… defaults not imported (<ExcType>)`; otherwise `… N default record(s) · M new · K approved` |
| Console / operator | `POST /api/registry/sync-defaults` | same function; auto-approves only for an administrator — a member's call submits new target records (PENDING_APPROVAL) and reconciles nothing |
| Sample skill (every trigger above) | `registry_console._ensure_sample_skill` | independent of who triggers: a new record is submitted (PENDING_APPROVAL, an administrator approves); on a bundle `version` change an APPROVED platform record is re-approved by `system` (`_approve_platform_target`, platform reason) and stays attachable, one still in review is re-submitted, DEPRECATED is left alone. Its bytes are the repo's `samples/skills/expense-report-writer` files (`upload_skill_bundle` → a version of its own, uploaded only when a record is about to name it; a refresh bumps the record version like any content write), and the record's creator is null, so its PUT / reimport are administrator-only. Only a creator-less row is the platform's: a member-authored skill under the name is never refreshed, deduplicated or approved, nothing is uploaded or created over it, and the result carries `name_held: true` |

Idempotent by name: a re-run answers `created: false` for every record and never
touches an existing record's content. Each result is
`{name, type, record_id, created, reconciled, status}`.

**Reconcile on every run.** Every bootstrap /
`sync-defaults` run that may approve (bootstrap or an administrator's) also
walks the **existing** target records and moves a platform-owned one that is still `DRAFT` or `PENDING_APPROVAL` to **APPROVED**
(DRAFT is submitted first; `decidedBy = "system"`, the platform `statusReason`),
reporting `reconciled: true` and logging `… → APPROVED (system-owned, reconciled)`.
*Platform-owned* means the record's MCP server URL is this workspace's `gateway_url`
(`registry_console.is_platform_target_record`); an MCP server a member registered —
even under a target's name — points elsewhere and is left alone (logged `… left
alone`). `APPROVED`, `REJECTED` and `DEPRECATED` records are decisions and are never
touched (a target an admin **disabled** stays DEPRECATED). The second run is a no-op
(`reconciled: false` everywhere).

**Ownership rule.** The records the import creates for the shared gateway's own targets
(whatever is attached to it) are platform-owned, like system presets: they are
moved DRAFT → PENDING_APPROVAL → **APPROVED** on creation through
`set_record_status`, with `decidedBy = "system"` (`PLATFORM_TARGET_ACTOR`) and
`statusReason = PLATFORM_TARGET_REASON`, so the wizard's `/attachables` and
`/records?status=APPROVED` list them right after bootstrap. Everything a member imports
— `register_mcp_server`, `register_skill*`, the sample skill record the same import
creates — keeps DRAFT → submit → approve. A workspace whose resource map has no
`gateway_url` (a spoke before its gateway stage; its gateway starts empty anyway)
imports no targets and only the skill, without calling `tools/list`.

## Skill bundle writes — content ownership, prefix semantics, reserved names

* **Who may rewrite a skill record's bytes.** Every content write onto an existing record —
  `PUT`, `POST …/reimport` and `DELETE` — goes through one rule,
  `registry_console.require_record_mutable` (creator-or-admin): `403
  registry.forbidden {created_by, created_by_name, record_id, action}`, a `null` creator
  (platform sample, administrator imports) is an
  administrator's.
* **Every content write is a version of its own.** A skill's files lie under
  `skills/_v/<16 hex>/<name>/` — a prefix with a random id, made for that one write
  (`schemas/skill_path.new_version_key`) — and the record's definition names it as its
  `path`. Register, import, the whole-bundle replace, re-import, the single-file edit
  (`_update_skill_md`: the other files of the current version are copied into the new one
  and the edited `SKILL.md` is written there) and the platform sample's refresh
  (`upload_skill_bundle`) all write a new version; **nothing is ever written into a prefix
  that exists.** So a prefix holds exactly one bundle, complete, from its first reader to
  its last, and what lies under a version does not change after the record that names it
  was approved. The content write and the return to DRAFT are one row update
  (`update_record`: new `path`, new version, DRAFT), so "the path of an APPROVED record" is
  always the content that was approved. If the row update fails the new version is removed
  again and the record names what it named. A record may name the unversioned prefix
  `skills/<name>/` — one prefix per name. Nothing writes there: it is a version like the
  others, and the record moves off it at its next content write.
* **Which versions are removed, and when.** The version a record named before a content
  write is deleted after the write when it can have no reader
  (`_drop_superseded_version`): it is a `skills/_v/…` version, the record was DRAFT,
  PENDING_APPROVAL or REJECTED when it named it — a version is pinned into an agent only
  while its record is APPROVED, and a record leaves APPROVED only by a content write or by
  being disabled, so such a version was never approved — and no record or live agent of the
  workspace names it. A version that was approved is kept: agents hold it. The unversioned
  prefix `skills/<name>/` is never removed by an edit. Deleting a record removes the prefix
  it names unless a record or a live agent still does (`delete_skill_objects`, below).
  Versions that were approved and then superseded stay in the bucket; nothing lists the
  bucket for what looks unreferenced.
* **A decision is on the content that was read.** `POST …/action` takes `version` — the
  record version the caller read; the console sends the one its page shows. It is
  **required to approve or publish a skill record** (`400 registry.version_required`):
  what an agent may attach is never approved without naming what was read. A record whose
  content was written since is `409 registry.record_changed {record_id, expected_version,
  record_version}` and is not moved. The transition itself is a conditional write
  (`set_record_status`: the row is still in the state and of the version that was read),
  so a content write that commits between the decision's read and its write cannot come
  out APPROVED — same `409`.
* **A version names one content.** Every content write bumps the record version from the
  one it read, and is conditional on the record it read (`update_record(read=…)`: the
  console's content writes pass the record as they read it before their S3 work; the row
  update carries the version and the instant that were read). A write overtaken by
  another — a re-import that waited a minute for its source while an edit landed, two
  edits at once — is `409 registry.record_changed`, writes nothing and removes the
  version it had uploaded. Otherwise the overtaken write would land under the SAME version
  string as the one that overtook it, and "approve, version 1.1.0" would pass on a bundle
  nobody had read.
* **Register claims the name before any upload**. `register_skill_bundle` →
  reserved-name refusals → `_require_new_name` → `upsert_record` (create-if-absent) → upload.
  A record that appeared after the name check (a concurrent register, a defaults sync)
  answers `created=False`: that is `409 registry.name_exists` with nothing uploaded — the other
  record's prefix is untouched and its row is never handed back. A failed upload after the
  claim deletes the uploaded keys and the claimed record. The claimed record is DRAFT while
  its files upload, so no deploy picks it up half-written.
* **A new record never inherits residue**. A refused delete, or files kept for an agent
  that holds them, can leave keys of a deleted same-name record in the bucket.
  The new
  record's files are a version of their own: the residue is not under it, and it is not
  touched either. The registry bootstrap stage's permission contract declares
  `s3:ListBucket` / `s3:DeleteObject` for removing a sample version that was never approved
  (`services/workspace_permissions.py`). Tests: `tests/test_skill_publish_integrity.py::
  test_a_new_record_does_not_write_where_an_earlier_record_of_the_name_wrote`. The console
  copy of `registry.forbidden` is pinned by
  `frontend/src/v2/pages/registry/registryForbiddenCopy.test.ts`.
* **Reserved names.** A system preset's Skill name answers `409 registry.name_reserved`;
  the platform sample skill's name (`SKILL_NAME`, `expense-report-writer`) answers
  `409 registry.sample_name_reserved` for every caller — it is registered by the defaults sync
  (`_ensure_sample_skill`) only. A member record that holds the sample name
  is left alone (`name_held`).

## What an agent may attach — approved skill records only

**An agent attaches only APPROVED Registry
skills.** The attach list (`GET /api/registry/attachables`) offers approved records
only, and a spec may name no other: the record's status is judged
on the server, in one place — `services/method_validation.require_approved_skills`:

* A record's path — `skills/_v/<version>/<name>/`, or the unversioned prefix
  `skills/<name>/` — stands for this workspace's skill record of that NAME. It is accepted
  when such a record exists and every record of that name is APPROVED.
* **The spec is pinned to what was approved.** The entry is replaced, in the spec that is
  stored and deployed, by the path the approved record names at that moment — whatever
  version the request wrote. A member who writes the path of an earlier version, of a
  draft's files or of the unversioned prefix gets the same thing as one who picked the skill
  in the wizard: the version approved at this publish. The version is never the request's
  to choose. An approved record that names no bundle of its own in this workspace's bucket
  is refused like a missing one.
* No record — never registered, or deleted since — is `422 agent.reference_missing`
  (`kind: skill`). A record in any other state (DRAFT, PENDING_APPROVAL, REJECTED,
  DEPRECATED, a status this build does not know) is `422 agent.skill_not_approved
  {field: skills, value, kind: skill, skill, status, record_id, decided_by: administrator,
  how_to_fix}`: the answer says which skill, what state it is in and that an administrator
  decides. Nothing is written and no job starts.
* Whoever asks. An administrator is refused like a member, and approves the record first.
* It is asked by every request that publishes a spec: `POST /api/agents`, `POST
  /api/agents/{id}/redeploy`, accepting or revising a recommendation (all three through
  `require_known_references`) and `POST /api/runtime-canaries`, whose candidate is a new
  version packaged from the agent's spec. The console has no other way to write a spec — a
  copy, a prefilled wizard and an edit are the first two routes. A runtime canary's promote,
  rollback and cleanup are not asked: they are the ways out of a canary and attach nothing.
* The whole list is judged at every publish, not only what the request added.

**What a deployed agent reads does not change until it is published again.** Its spec names
one version, and a version's files are never written again (above). A Harness agent, which
downloads its skills from S3 when a session's environment first needs them, and a
`zip_runtime` package stage, which runs in the job after the request has answered, both
read the version that was approved when the publish was judged. The next publish pins the
version approved then: an edit reaches an agent only after an administrator approved it
AND the agent was published again.

**A runtime canary keeps the versions its champion reads.** `POST /api/runtime-canaries`
asks the same judgement — a skill that left APPROVED is refused — but does not re-pin
(`require_approved_skills(…, pin=False)`): the candidate is a new version of the same
runtime under the role the last publish derived, which may read the versions that publish
pinned and no other, and the canary compares the edit, not a newer skill. Its spec is the
agent's stored spec, never a request's text. A promote therefore changes no skill; the
next ordinary publish pins the versions approved then.

**A skill that leaves APPROVED after it was attached** — its creator edits the content (the
record goes back to DRAFT), an administrator disables it (DEPRECATED), the record is
deleted — is refused at the agent's next publish, until the record is approved again or the
skill is taken off the agent. The deployed agent is not stopped or changed by the record's
change. What it
reads meanwhile, for both methods:

| The record | What an agent that holds the skill reads until its next publish |
|---|---|
| Disabled (DEPRECATED), or edited and then rejected | the version it was published with — the approved one; its files stay |
| Content edited (record back to DRAFT, naming a new version) | the version it was published with; the edit is under another prefix |
| Edited, approved again | still the version it was published with; the new one from its next publish |
| Record deleted | the version it was published with: the delete leaves the files of the version the record named while a live agent holds them (`kept_for`), and never touches an earlier approved version |
| Record deleted, then the name registered again | the version it was published with; the new record's files are a version of their own |

**A record that names the unversioned prefix `skills/<name>/`** needs no step. The prefix
is what its agents' specs name and what their runtimes read; nothing writes there, so
those agents read what is there until they are published again. What lies under that
prefix is not known to be what was approved. Where the record is not APPROVED, a Harness
agent that holds the skill goes on reading those files and its next publish is refused.

Tests: `tests/test_skill_approved_content.py` (through the routes: edit, bundle replace,
re-import, delete and re-register, an edit before the package stage, an agent that names
the unversioned prefix),
`tests/property/test_registry_state_machine.py` (invariant: the files under a version that
was once approved are what they were then, or gone with the deleted record).

**A bundle attached without a record is not under this rule.** The create wizard's
"upload a zip" / "import from Git" (`POST /api/registry/skills/inspect`, then `POST
/api/agent-skills/import`, both behind `agents.deploy`) puts a bundle under
`agent-skills/<id>/<name>/` for the agent being built and creates no record — by design
(`routers/agent_skills`): a skill somebody carries on their own agent without publishing it
to everybody. There is no status to ask, so it attaches. It passes the same checks as a
Registry import, because it is the same code up to the upload: the inspect step
(`bundle_from_zip` / the git and url acquirers — symbolic links, absolute paths and `..`
refused, at most 200 files and 50 MB uncompressed, counted while extracting), the staging
entry bound to the person and workspace that inspected, `validate_bundle` again at import,
and `upload_bundle_files`. Neither path looks at what a file contains: a script in a bundle
is ordinary content, and a file's mode does not reach S3. What the Registry import adds is
the record and its review — which is the difference that matters here: **the files of a
skill an administrator rejected can be uploaded this way and attached.** The
rule above does not close that path. The wizard says so where the buttons
are.

**An attached bundle goes when no agent holds it any more.** No record owns such a bundle
and no page lists it, so nothing else would remove it. `services/attached_skills` removes it
at two moments:

* the agent's delete — residue step `skill_bundles` of `DELETE /api/agents/{id}`: every
  attached bundle one of the agent's specs named, the current spec and each published one
  (`spec_snapshots`), so a bundle dropped in a re-publish whose own removal never ran is
  found too;
* a re-publish that takes the bundle off the agent — once that publish has SUCCEEDED, in
  the deploy job's finalizer (the job's log says what was removed or kept). Not at the
  request: until the new version serves, the earlier one reads the prefix. Not after a
  failed publish. Not while a runtime canary still names the agent (beside a rollback that
  began, sessions keep going to the canary's stable endpoint, an earlier version); the
  agent's delete removes it then.

What may be deleted is decided positively: the path is an attached bundle of this
workspace's artifacts bucket, a spec of THIS agent named it, and no live agent of the ledger
— any workspace, since two workspaces of a region share a bucket — lists it. The bucket is
never listed for "bundles nobody references": an upload waiting in the wizard for an agent
that is not created yet has no holder either, and it stays (such an upload is still left
behind when the wizard is abandoned). A Registry record's bundle is never removed here. A
failure never fails the delete or the publish; it is reported with counts and S3 error
codes, and the report names bundles and counts only — which other agent holds a bundle is
in the backend log.

Tests: `tests/test_attached_skill_cleanup.py` (the removal, through the routes);
`tests/test_skill_approved_only.py` (through the routes, as a member);
`frontend/src/lib/api-skill-not-approved.test.ts` (the refusal names the skill and its state
in the reader's language).

## Import Gateway targets — selective gateway → MCP record import

Registry → **Import Gateway targets** (`v2/pages/registry/ImportGatewayDialog`, state machine in
`lib/gateway-import.ts`) opens a dialog over two routes
(`routers/registry.py` → `registry_console.gateway_import_preview` /
`import_gateway_targets`); `POST /api/registry/sync-defaults` is the non-selective import
the bootstraps call. The dialog's confirm runs the selective
import below (gateway picker + per-target checkboxes, all ticked by default).

| Route | Result |
|---|---|
| `GET /api/registry/import-gateway/preview` | `{gateways[{gateway_id, name, gateway_arn, gateway_url, auth, auth_warning, platform, live_error, targets[{target_id, target, target_status, tools, tool_source, record_id, status, imported, held, held_by}]}]}` — every MCP Gateway of the account/region (the Governance inventory, `GetGateway` + `GetGatewayTarget` detail each), platform gateway first. Read-only. `tools`/`tool_source`: what the import would declare — `live` (the platform gateway's `tools/list`, grouped by the `target___` prefix), `schema` (Governance's `discover_actions` over the target's control-plane schema: Lambda/OpenAPI/static MCP/Smithy/connector) or `none` (a dynamic MCP-server target the live list does not know → the descriptor omits the listing). `record_id`/`status` = the registry record already holding the target's name; `imported` when it is this gateway's own record (server URL = the gateway URL), `held` when another server owns the name; `held_by` (read-only, `null` unless `held`) = `{record_id, name, status, origin, gateway_id?, gateway_name?}` — `origin: gateway` when the holder's server URL is the `gatewayUrl` of a gateway in this same inventory (no extra AWS call), else `member` (an external MCP server URL). The import's failure item carries the same `held_by`, resolved against the platform gateway (by `resources.gateway_url`, named by its id) and the requested gateway only. Additive: per target `endpoint`, `endpoint_kind`, `origin`, `will_approve`; per gateway `will_approve`, `member_submissions_to_approve` (see below). |
| `POST /api/registry/import-gateway` `{gateway_id?, target_ids?, refresh?}` | `{gateway_id, gateway_name, gateway_arn, auth, platform, live_error, results[{name, target, target_id, gateway_id, record_id, created, reconciled, refreshed?, status, tool_source, auth_warning?, error?, error_code?, held_by?}]}` — `gateway_id` defaults to the platform gateway (`resources.gateway_id`, else derived from `gateway_url`; 503 `gateway.not_bootstrapped` when neither exists), `target_ids` omitted = every target; an unknown target id is 404 `registry.gateway_target_not_found` (`detail.target_ids`) **before any write**; an unknown gateway is Governance's 404 `governance.gateway_not_found`. |

Per target the import upserts one MCP record named after the target — unique by name
within the workspace, exactly as `ensure_default_records` does it:

* **Platform gateway** (this workspace's `gateway_url` / `gateway_id`): the same
  semantics as `sync-defaults` to the letter — tools from the live `tools/list`
  (falling back to the control-plane schema when the gateway does not answer; the
  response then carries `live_error`), a new record is APPROVED on the spot by `system`
  (`PLATFORM_TARGET_ACTOR` / `PLATFORM_TARGET_REASON`), an existing record of the
  gateway still in DRAFT / PENDING_APPROVAL is **reconciled** to APPROVED
  (`reconciled: true`), anything else is `created: false` and left alone.
* **Any other Gateway** of the inventory: a member import. The record is created and
  **submitted** (PENDING_APPROVAL) so an administrator approves it — the flow
  `register_mcp_server` and the sample skill follow; the AWS account is not the
  workspace boundary, so nothing a member points the console at is auto-approved.
  Re-imports answer `created: false` with the current status and are never reconciled.
* **Non-IAM/non-NONE authorizer** (`CUSTOM_JWT` → `auth: oauth`, anything else →
  `unmapped`): the record is still created, but every result item carries
  `auth_warning` (the same reason `attachables` reports), the record description ends
  `· outbound auth <auth> · Gateway outbound auth is not mapped …`, and the descriptor's
  `gateway.auth_note` repeats it — so binding shows why the target is not attachable.
* **Name collision**: a name held by a record that is *not* this gateway's (a
  member-registered MCP server, another gateway's target) is a failure item —
  `error_code: registry.name_held`, `error` naming the holder's id and status,
  `record_id` = the holder — never a duplicate, never an overwrite or re-point.

**Refresh: the one way an existing record follows its gateway.** A service behind
a target gains, loses or changes a tool; the record the first import made goes on listing
the old ones, a repeated import leaves it alone, and `POST …/records/{id}/reimport` is for
git / url skills. Deleting the record is not the answer: agents hold it by id. With
`refresh: true` the import rewrites its own record when the tool definitions it lists are
not the ones the import would write now (`_refresh_own_record`; compared exactly, the
stored document parsed once), and each result item carries `refreshed`. The review rules
are the import's own:

* **An administrator's.** A member's request with `refresh` is 403
  `registry.refresh_admin_only` before anything is read or written. These records have no
  creator, so their content is an administrator's (the creator-or-admin rule); and a member
  can add a target to the platform gateway, so a member's request must neither publish what
  the gateway lists now nor take an approved record out of the catalog.
* **Only the import's own record**, asked of the row that would be rewritten (the name is
  looked up, then upserted: a registration that lands in between is judged itself). A name
  somebody's record holds is `registry.name_held`, untouched.
* **Never from a list that could not be read.** When the tool list is unknown
  (`tool_source: none`), or, for the platform gateway, is not the live `tools/list` (the
  gateway did not answer, or does not list the target), the item fails with
  `registry.refresh_unavailable` — also for a record that happens to be up to date, since
  that cannot be said — and the record keeps the list it has.
* **Not a record that is REJECTED or DEPRECATED.** One that would need rewriting is a
  failure item (`registry.not_refreshable`), untouched; one that lists the same tools is
  no failure.
* **New content re-enters review, and is settled as a new record of that gateway is.** The
  write is the ordinary content write (`update_record`, conditional on the record as read:
  minor version bumped, back to DRAFT). Then the record is submitted and, for the
  **platform gateway**, approved by `system` with the platform reason — what an
  administrator's import does to a new platform target; a record of **any other gateway**
  stays in PENDING_APPROVAL (`REFRESHED_REASON`) for an administrator, and is not offered
  for attaching until approved. Each step is conditional on the record exactly as the
  step before left it (`set_record_status(…, read=)`): a reject does not bump the version,
  so naming the version alone would let the approval land over it.
* **A write or a decision that overtook a refresh** is a failure item of its target (409's
  code, `registry.record_changed`), not of the request; the record is in the state that
  write left, and an administrator's next import with `refresh` finishes it (the platform
  gateway's record still in review is reconciled; another gateway's left in DRAFT is
  submitted).

A record that lists the same tools is not rewritten — an edited description, or the missing
`gateway` block of a record the defaults sync made, is not a changed tool list — and when
one is rewritten a description somebody wrote is kept (the generated `Gateway target …`
one follows the tool count). Without `refresh` a repeated import,
`sync-defaults` and the bootstrap leave an existing record's content alone. The record
keeps its id, creator and URL, so an agent that holds it (`tools[].config.record_id`, with
its own list of the tools it mounted) is not touched; the create wizard offers the new
list. The console's dialog does not send `refresh`; `integration/scripts/coa-wiring
register-catalog` does. Tests: `tests/test_registry_refresh_gateway_record.py`.

**Descriptor fields (additive).** `registry_backend.build_mcp_descriptors(…, gateway=)`
stores the block verbatim as `descriptors.mcp.gateway`:
`{gateway_id, gateway_arn, auth, runtime_tools[, auth_note]}` — `gateway_arn` is AWS's
own `gatewayArn` (already in the workspace partition; built with
`WorkspaceContext.arn("bedrock-agentcore", "gateway/<id>")` only when a detail lacks
it), `auth` ∈ `aws_iam | none | oauth | unmapped`, `runtime_tools` the tool names the
record declares. `descriptors.mcp.server` / `.tools` keep the shape their readers expect
(`_mcp_record_url`, `_declared_tools`, the console's `descriptorExcerpt`); a record the
defaults sync made carries no `gateway` block and is recognised as a platform record by
its server URL.

**What an administrator's import approves.** An
administrator's platform-gateway import ticks every target by default, and its reconcile
promotes the PENDING_APPROVAL rows a member's sync / import had only submitted.
The preview says which rows those are:

* **Endpoint.** Every target row names its `endpoint` / `endpoint_kind`, taken from the target
  detail the inventory already fetched (`_target_endpoint`, no extra AWS call): an MCP-server
  URL, a Lambda function ARN, an API Gateway `restApiId/stage`, or `null` for schema-only
  targets.
* **Origin.** This gateway's own record carries `origin` (`platform_target_origin`): `member`
  when it waits in PENDING_APPROVAL, `platform` otherwise. The platform's own path never
  leaves its record in PENDING: an approving trigger goes straight to APPROVED. So only a
  member's trigger or a console submit queues one. A member-triggered
  submission carries the reason `MEMBER_TRIGGERED_REASON`, visible on the record.
* **Will be approved.** For an administrator (`gateway_import_preview(…, auto_approve=)`, from
  the route's identity) each platform record still DRAFT / PENDING_APPROVAL is
  `will_approve: true`. The gateway carries `will_approve` and `member_submissions_to_approve`
  counts. A member's preview tags nothing, because a member's import never approves.
* **Console.** The dialog adds an Endpoint column and tags the rows 「成员提交」 / "Submitted by a
  member" or 「平台」 / "Platform", plus 「将被批准」 / "Will be approved". Above the table, a
  warning counts the TICKED member submissions: "N record(s) submitted by members will be
  approved by this import." / 「本次导入将批准 N 条由成员提交的记录。」 Every target stays
  ticked by default.

Tests: `tests/test_registry_platform_record_guard.py::
test_admin_preview_tags_member_submitted_rows_that_the_import_will_approve`,
`…::test_admin_preview_counts_a_platform_draft_as_will_approve_not_as_a_member_submission`,
`…::test_an_approved_or_held_row_is_never_will_approve`; `lib/gateway-import.test.ts`
(`memberApprovals`), `v2/pages/registry/ImportGatewayDialog.test.tsx`.

Route policy (`core/route_policy.py`): the preview is `MEMBER`; the import is
`perm:agents.deploy` (parity with `sync-defaults` and `POST /api/registry/records`), so a
member who was not granted that permission is refused by the route. Tests: `tests/test_registry_import_gateway.py` (real
`LocalRegistryBackend`, stubbed control plane + `tools/list`); frontend
`lib/gateway-import.test.ts`, `v2/pages/registry/ImportGatewayDialog.test.tsx`.

**Agent delete removes the A2A record.** `deployer/registration.py` creates one A2A
record per deployed agent (auto-submitted). `DELETE /api/agents/{id}` deletes it
(`deployer/teardown.py::_step_registry_record`) — only when the id on
`Agent.registry_record_id` is an A2A record of the same name; an id that drifted onto
another kind/name is skipped and reported, never deleted. Delete, not DEPRECATED: a
record for a runtime that no longer exists has nothing left to retire.

## A2A consumer path — `attachables.agents` and the `ask_<agent>` tool

An APPROVED A2A record is not only read (the live card): another agent of the workspace
can mount it as a tool. The path:

| step | where | behaviour |
|---|---|---|
| catalog | `registry_console.attachable_records()` → **`agents`** (`_a2a_attachables`) | every APPROVED `A2A` record of the workspace, joined to the ledger agent whose `registry_record_id` is the record (`_agents_by_record`, same chain as the live-card route). Row: `{name, description, record_id, agent_id, runtime_arn, url, skills[{id,name,description}], attachable, attachability_reason}`. `url` is the stored card's data-plane URL; `runtime_arn` is set only when the owning agent is an **active A2A server of this workspace** — an orphan card (registered by hand), a non-A2A agent or a failed/deleting one is listed with the reason and `attachable: false`, never offered. 60 s cache per workspace; `agents` is always present |
| spec | `schemas/agent.py::ToolRef(type="a2a", name=<record name>, config={record_id, runtime_arn, agent_id?, url?, description?})` | `name` must match `^[a-z][a-z0-9-]{0,47}$` (it becomes the `ask_<name>` tool); `runtime_arn` is validated structurally (`arn:<partition>:bedrock-agentcore:<region>:<account>:runtime/<id>`, any partition). `AgentSpec` accepts it for `harness` and `zip_runtime` (protocol `http`) only; `protocol=a2a` (the server template has no tool channel), `code_bundle` (converted), and `byoc` (tools without auth) are refused |
| wizard | `frontend/src/lib/agent-spec.ts::a2aToolRefs`, V2 `AgentsField` (Harness + Strands cards) | the live catalog row wins (current ARN/url/description); a pick the catalog no longer lists re-publishes its stored config verbatim; a pick with neither is dropped (the backend would refuse it). Keys `v2.agents.wizard.{agents,noAgents,agentsHint}` |
| runtime | `templates/a2a_support.py` + `a2a_tools.py.tmpl` | one plain `@tool def ask_<slug>(message: str) -> str` per peer (docstring = generated description, also in `DEFAULT_TOOL_DESCRIPTIONS` for the config-bundle contract; the prompt gains a `## Other agents` section). The tool calls `bedrock-agentcore:InvokeAgentRuntime` on the peer's ARN with the standard A2A JSON-RPC `message/send` envelope — the same one `rt.invoke_a2a_text` sends — signed with the **consumer's execution role** (boto3 default session); `runtimeSessionId = sha256("<consumer session>|<peer arn>")` (stable per consumer session and peer, ≥ 33 chars; the Strands entrypoint binds the session per turn, a Harness falls back to `BedrockAgentCoreContext.get_session_id()`). Errors come back as `[a2a error] <peer>: …` text so the model can tell the user; a call the service did not carry out is the exception's type and the service's error code (`ClientError: AccessDeniedException`) — its sentence names both runtimes by ARN and goes to the runtime's log. Strands inlines the source; the Harness bundle writes `launchpad_a2a_tools.py` and grafts it on (harness-template.md) |
| IAM | `agent_iam.policy_document` → Sid `A2AInvokeMountedPeers` | `InvokeAgentRuntime` on exactly the mounted runtime ARNs (+ `<arn>/runtime-endpoint/*`); `A2AInvokePeerRuntimes` (`runtime/*`) is the statement of A2A *servers* |

**Why a minimal client and not `strands_tools.a2a_client`.** `strands-agents-tools` (read
in 0.8.11 and 0.8.12; the platform resolves `>=0.8.11,<0.9`) does ship
`A2AClientToolProvider`, but it resolves the agent
card and sends messages over plain httpx to a URL. Every Launchpad runtime is AWS_IAM-inbound
and only reachable through the signed data-plane API, so that provider cannot talk to a
peer here; the template's client (≈100 lines, no new dependency — boto3 is already a
platform pin) is the whole integration.

## Contract notes

- The backend is registered through `registry_backend.set_backend()` in
  `app/main.py::create_app`. `services/registry_console.py` is Protocol-backed (no
  `boto3` registry client), and the routes of `routers/registry.py` call into it.
- `LocalRegistryBackend.upsert_record` is create-if-absent: `created=False` on a same-name
  match, never an overwrite.
- `wait_record_settled` is an immediate `get_record`.
- `list_discoverable_records` raises `ValueError` on an unknown type → 422.
- `set_record_status` is the state-machine primitive (table above).
- `data_plane_invocations_url` percent-encodes the ARN (covered by
  `test_registry.py::test_a2a_card_data_plane_url_is_partition_aware_and_percent_encoded`).
- There is no per-Gateway governance `registry-preview/import/retire` surface:
  `sync-defaults` and the import above are the gateway → MCP record import; `disable` is
  retirement.
- Tests: `test_registry.py`,
  `test_registry_{manage,update,reimport,skill_ingest,live_agent_card,attachables,search,local}.py`.
