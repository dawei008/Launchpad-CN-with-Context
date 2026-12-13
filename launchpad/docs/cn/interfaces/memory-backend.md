# Interface: memory backend (implemented by SelfHostedMemoryBackend)

> **Every model call goes through the model gateway.** The extractor and the
> hub embed and summarise with the registry's `embedding` and `memory_extract` rows on an
> OpenAI-compatible provider (`OpenAIEmbedder`, `OpenAIChat`). The Lambda has no model,
> region or credential variable of its own. No embedding model is built in: long-term
> memory is refused with `embedding.none_registered` until one is registered. The mechanism
> is in [model-credential.md](model-credential.md) § *Memory extraction and embeddings*.

The Python signatures are also copied in
`docs/cn/interfaces/features.md`; this file adds call sites, error/status semantics and
contract notes for whoever implements `MemoryBackend` (self-hosted Memory on OpenSearch/S3).

**Implemented** by `backend/app/services/memory_selfhosted.py::
SelfHostedMemoryBackend`, registered in `app/main.py::create_app` when `"memory"` is
in `Settings.features`. Storage: S3 snapshots `memory/<store>/<actor>/session_<sid>/…`
(events written by the runtime hook; see `memory-runtime.md` §3), OpenSearch
`launchpad-<env>-memory` (long-term records) and `launchpad-<env>-jobs` (extraction job
status) on the environment's own OpenSearch domain (`lp-memory-<region>-<env>`, stack
`launchpad-memory-domain-<env>`), reached by the hub and the extraction function through
the FGAC role `launchpad_memory_rw_<env>` and by each agent through a read-only role of its
own ("What an agent's role may do with memory", below)
(`app/core/naming.py::index_name` / `index_patterns` / `security_role_name`;
`memory_bootstrap.py` provisions them), and SQLite `memory_stores` (console-created stores; the workspace default
`launchpad_memory-<workspace_id>` is synthesized on read until the console edits it for
the first time). Substrate keys: `MEMORY_RESOURCE_KEYS`
(`services/memory_bootstrap.py`) — missing ⇒ every substrate-touching call raises 503
`memory.not_provisioned` and `memory_overview(ws)["configured"]` is `False`.

## Where it lives

`backend/app/services/memory_backend.py` defines `MemoryBackend(Protocol)` plus
`set_backend(impl) / backend_or_none() / get_backend()`, and a set of **pure helpers**
that have no backend and work regardless of registration: `scoped_actor(agent_id,
base_actor)`, `spec_memory_id(agent_spec)`, `memory_id_or_none(workspace)`,
`decode_actor(actor_id)`, `decode_record_text(raw)`.

## Methods — signature, return shape, caller

| method | return shape | called from |
|---|---|---|
| `memory_overview(ws)` | summary dict | `GET /api/memory/overview` |
| `get_strategies(ws)` | `list[dict]` of long-term strategies | internal — feeds `resolve_namespaces` |
| `list_actors(ws, next_token=None, max_results=None)` | `{items, next_token}`; each item carries `decode_actor()` fields | `GET /api/memory/actors` |
| `list_sessions(ws, actor_id, next_token=None, max_results=None)` | `{items: [{session_id, …}], next_token}` | `GET /api/memory/sessions` |
| `list_events(ws, actor_id, session_id, include_payloads=True, next_token=None, max_results=None)` | `{items, next_token}` — **AgentCore-shaped**, see Contract notes | `GET /api/memory/events`; `services/observability.session_transcript` |
| `resolve_namespaces(ws, actor_id, strategies=None)` | `[{strategy_id, namespace, resolvable}, …]` | `GET /api/memory/namespaces`; `/records`, `/records/search` (derive namespace from `(actor_id, strategy_id)`) |
| `list_records(ws, namespace, strategy_id=None, next_token=None, max_results=None)` | `{items, next_token}` of long-term records | `GET /api/memory/records` |
| `search_records(ws, namespace, query, top_k=5, strategy_id=None)` | `dict` — semantic retrieval result | `POST /api/memory/records/search` |
| `delete_record(ws, record_id, actor_id)` | `{record_id, actor_id, namespace, strategy_id, deleted: true}` | `DELETE /api/memory/records/{record_id}?actor_id=…` — the only mutation in `routers/memory.py`; `actor_id` is mandatory and the backend checks the stored `store_id` **and** `actor_id` before deleting, so a record of another actor/workspace answers 404 `memory.not_found` and is never removed. Route policy: the page's read permission (`memory.manage` or `agents.deploy`); the handler requires an administrator or the member whose own memory the actor is (`<agent>__<their username>`, `decode_actor` — whoever created the agent), 403 `memory.record_forbidden` otherwise (an unscoped actor is admin-only). The record listings carry `can_delete` for the console. Self-hosted: one `delete_doc` on the memory index — there is no per-record S3 object (S3 holds session snapshots and turn events only) — preceded by the unlinking of the record's merge-v2 history neighbours (below: "the record delete unlinks"; undone when the delete fails) |
| `list_extraction_jobs(ws, actor_id=None, session_id=None, strategy_id=None, status=None, next_token=None, max_results=None)` | `{items, next_token}` | `GET /api/memory/extraction-jobs` |
| `create_turn_event(ws, actor_id, session_id, prompt, answer)` | `dict` | chat/invoke write path (one USER/ASSISTANT turn) |
| `retrieve_records(ws, namespace, query, top_k=3)` | `list[dict]` | runtime prompt enrichment |
| `session_memory_summary(ws, actor_id, session_id, memory_id=None)` | `dict` | `GET /api/chat/{agent_id}/memory` |
| `list_memory_resources(ws)` | `{items: [{id, …}]}` | `GET /api/memory/resources` |
| `get_memory_resource(ws, memory_id)` | detail dict | `GET /api/memory/resources/{memory_id}`; admin `/adopt` probe |
| `create_memory_resource(ws, name, description, event_expiry_days, strategies, namespace_keys=None)` | created detail (`id` set) | `POST /api/memory/resources` |
| `update_memory_resource(ws, memory_id, *, description=None, event_expiry_days=None)` | refreshed detail | `PUT /api/memory/resources/{memory_id}` |
| `delete_memory_resource(ws, memory_id)` | `{id, deleted: true, cleanup: {s3, index: ok\|skipped}, cleanup_warnings: [...]}` | `DELETE /api/memory/resources/{memory_id}` — the ledger row is deleted and committed first; the two storage purges (the store's S3 prefix, `delete_by_query` on the memory index) are best-effort, every step guarded (below: "the store delete purges best-effort") |

Every method takes the `WorkspaceContext` it targets first (`ws` above).

**Agent delete purges the agent's long-term records.** Per-agent memory
is scoped through `scoped_actor` (`<agent_id>__<human>`), so the records belong to the
agent and go with it: `deployer/teardown.py::cleanup_residue` runs one more best-effort
step, `memory_records`, right after `memory_snapshots`. It calls the module function
`memory_selfhosted.purge_agent_records(ws, agent_id, memory_id=None)` — a single
`delete_by_query` on the environment's memory index (`naming.memory_index()`,
prefix-aware) filtered on the store the spec pins (or the workspace default) **and** the
actor prefix `<agent_id>__`, so a neighbour agent's records and another store sharing the
index are untouched. Reported like every residue step (`deleted · N record(s)` /
`skipped` when the workspace has no substrate or the agent left no records / `failed`
with the error type), surfaced in the `DELETE /api/agents/{id}` response (`removed`,
`failed`, `steps`).

**The store delete purges best-effort.** The delete is complete
once the ledger row is gone — a retried `DELETE` would only 404 — so nothing a storage step does
after the commit may turn into an error on the delete the member asked for. Both steps are
guarded the same way: the S3 prefix purge (`list_objects_v2` + `delete_objects` pages) and the
OpenSearch `delete_by_query`. A step that raises — a non-2xx answer, a transport failure the
retrying pool gave up on, a botocore `ClientError` such as `AccessDenied` /
`SlowDown` — is reported `skipped` in `cleanup` with one `cleanup_warnings` line (`s3: ClientError:
AccessDenied (ListObjectsV2)`, `index: ReadTimeoutError` — `redacted_error`: type + status / error
code + operation, never a body) and one WARNING log line, and the NEXT step still runs. **A
`DeleteObjects` that answers 200 with `Errors[]` is a failure too:** S3
deletes what it can and names the keys it refused (a per-key AccessDenied, a lifecycle lock) in
the body; the purge deletes through the one reporting deleter (`services/s3_sweep.py`:
`DeleteObjects` in batches, every answer's `Errors[]` read) and raises `S3SweepResidue` for the
refused keys, so the step is `skipped` with `s3: S3SweepResidue: 2 of 3 objects refused
(AccessDenied ×2)` — counts and S3 codes, never a key or a message — instead of `deleted: true`
with the keys still under `memory/<store>/`. There is no retry job: an
operator re-runs the purge by hand from the warning (`aws s3 rm --recursive` on the prefix /
a `delete_by_query` on `store_id`). The managed registration is dropped after the backend returns
(`memory_ownership.forget`).

## No backend registered

`memory_backend.get_backend()` raises `AppError("feature.unavailable", ..., {"feature":
"memory"}, status_code=503)` (`app.core.features.feature_unavailable`). Routers call
`_guard(memory_backend.get_backend().<method>, ...)` — `_guard`
(`routers/memory.py`) lets domain errors (incl. `feature.unavailable`) pass through
untouched, same pattern as `routers/chat.py`; an AWS `ClientError` is left to the
global handler in `app.core.errors`. **Ledger-side guards run before the backend
lookup** — see Contract notes below (404/409 precede the 503).

## How a node registers a backend

```python
from app.services import memory_backend
memory_backend.set_backend(SelfHostedMemoryBackend(...))  # at app startup
```

`memory_backend.backend_or_none()` is for callers that want to no-op rather than raise
(e.g. an optional best-effort read).

## A member reads only their own actors (both visibility modes)

The memory console (`routers/memory.py`) is a read surface over the whole store, so the backend
lists every actor of the workspace. Visibility is decided in the router, per request, through
`_Hidden` (`_hidden(db, ws, viewer, request)`), which combines two axes:

* **hidden agents** (`agent_access.HiddenAgents`, users-and-ownership.md §7): the actors
  `<agent>__<human>` of agents workspace isolation hides from the caller, their sessions (ledger
  attributed) and namespaces carrying them;
* **the caller's own human**: for every member — in a `shared` workspace as in an `isolated`
  one (short-term events are the conversation, long-term records what was
  extracted from it: users-and-ownership.md §7.1) —
  an actor is theirs iff its human segment — `decode_actor(actor_id)["human_actor"]`, the part
  after the first `__` — equals their signed-in username, the ledger's human actor
  (`routers/chat._caller`: `identity.username`, `"river"` only on the open console where nobody
  filters). An unscoped actor (no `__`, written outside the platform) is theirs only when it IS
  their username; the shared `default` actor is nobody's. Administrators and the open
  console have `own_human = None` and this axis hides nothing. The reads also ask for
  `memory.manage` or `agents.deploy` (`route_policy.MEMORY_READ`).

Effects: `GET /api/memory/actors` and `GET /api/memory/extraction-jobs` (without `actor_id`)
drop every other human's actors; `GET /sessions`, `/events`, `/namespaces`, `/records`,
`/extraction-jobs?actor_id=`, `POST /records/search` and `DELETE /records/{id}` keyed by another
human's actor answer **`404 memory.actor_not_found`** — the envelope a hidden agent's actor
already got, so an actor id is never probeable (403 would confirm it exists). A namespace
(`/facts/<actor>`, `/summaries/<actor>/<session>`; the catalog substitutes `{actorId}` as one
whole segment) is readable by a scoped member only when it carries no foreign scoped actor AND
at least one segment that is their own actor — the strategy words carry no `__`, so an unscoped
foreign actor (`/facts/default`) cannot be told from one by shape, and the member's own resolved
namespaces always name their actor. The record delete asks afterwards whether the actor is the platform's partition of the
caller's own memory (`memory.record_forbidden` for an unscoped one). Tests: `tests/test_memory_actor_scope.py`,
`tests/test_agent_visibility.py::test_memory_console_hides_hidden_agents_actors`.

## What an agent's role may do with memory

An agent's process holds its execution role, and a member who builds an own-code agent
(or an agent with a shell tool and an injected instruction) does with that role whatever
it may. So what the role may do is held to the agent's own actors — `<agent id>__…`,
`memory_backend.scoped_actor` — in each of the three places memory lives
(`services/memory_access.py`). In S3, on the queue and for every write on the index that
is decided by IAM and by the platform's own check, and it is whole. For READS on the index
it is decided by the index's engine, and it is not whole: see "What stays possible".

| where | what the agent's role may do | where it is decided |
|---|---|---|
| S3: events, session snapshots | read, write, delete and list under `<prefix>/<store>/<agent id>__*` — not the store, where the other agents' events lie | the role's policy (`agent_iam._memory_statements`, [memory-runtime.md](memory-runtime.md) §5) |
| the memory index | a search and a read by id, and no write, change or delete of any record. An ordinary search and a read by id answer with the records of its own actors; what a search can learn beyond them is the engine's to decide ("What stays possible") | the role's policy (`_search`, `_doc/*`) and the agent's own security role on the index, `launchpad_memory_agent_<env>_<agent id>`: `indices:data/read/search` + `indices:data/read/get` on `launchpad-<env>-memory` with document-level security `actor_id` prefix `<agent id>__`, mapped to that one role ARN (`memory_bootstrap.ensure_agent_access`) |
| the extraction queue | send; the function acts on a message only when the role that SENT it is registered for the agent the message names | `lambdas/memory_extractor/handler.py::check_sender` |

The read-write role `launchpad_memory_rw_<env>` is mapped to the shared execution role and
the extraction function, never to an agent role, by pattern or by name. The records are
written by the extraction function; the runtime library never wrote one.

**Who sent a message.** SQS stamps every message with its sender's role id (`SenderId`,
`<role id>:<session name>`), which no sender chooses. When an agent with memory on is
deployed the hub writes `memory-senders/<role id>.json` into the memory bucket —
`{"agent_id", "providers": [{"credential_provider", "base_url"}, …]}`, the providers being
every address-and-credential pair of the model registry at that moment — beside the memory
prefix, where no agent's role is granted a key and the bucket's expiry rule does not
reach. The function reads the entry for every message and then:

- no entry for the sender (or it could not be read): the message is **redelivered**, and
  reaches the dead-letter queue if nobody registers the sender. Never acted on, never
  dropped: an agent deployed before the entries existed gets its entry from the bootstrap
  (`memory_access.register_senders`, in the memory stage of every update — also when a
  step of that stage failed on a substrate that is in use; the update's output carries
  `memory extraction senders: N registered · M unchanged · 0 failed`);
- the actor is not `<the entry's agent id>__…`, the event key is not exactly
  `<prefix>/<the message's store>/<its actor>/session_<its session>/events/<name>`, or the
  message names another bucket: the message is **dropped**, with one WARNING line that
  names the sender's role id and the agent — never the actor — before an object is read or
  a request sent;
- a model block (`extract_model`, `embedding`) names an address or a credential provider
  the entry does not hold: nothing is read and no request is made, and the message is
  **redelivered** — after three receives it is in the dead-letter queue, kept for 14 days.
  It is not dropped because it is usually nobody's forgery: see the next paragraph.

A provider whose address changed is in an agent's entry from its next deploy (or the next
bootstrap); the blocks baked into the agent's environment change only with a deploy. So
after an address changed, the agents with memory are published again: until one is, its
extraction messages name the old address, are refused from the moment its entry lists the
new one — the next host update, which nobody connects with it — and end in the dead-letter
queue with a WARNING line per receive that names the agent. Those messages keep naming the
old address: publishing the agent again makes its NEW turns extracted, not the ones in the
dead-letter queue. The hub itself sends no extraction message today (`create_turn_event`
has no caller in the product); a sender that is not an agent's role has no entry.

**An environment upgraded from a release that granted more** (1.0.8 – 1.0.11: the whole
store in S3, the index read-write through a wildcard mapping of every agent role, no check
of the sender). Its roles and its mapping were written by that release and stay until the
operator's step: `sudo scripts/agent-memory.sh narrow` lists, per agent, the memory
statements of its role as they are and as they will be, whether its index role and its
sender entry exist, and the agent roles the read-write mapping still names; `narrow --apply`
writes the index role and the sender entry (they add), then the narrowed policy
(`agent_iam.narrowed_memory_statements` — only the memory statements, by Sid; nothing is
added to a role without them), and takes the agent roles out of the mapping last, only when
every agent has its own index role. No agent is deployed again; a step that cannot be done
is listed and the others go on.

The step narrows an agent's OWN role, so it also reads which role each agent with memory
on really runs as (`GetAgentRuntime`): an agent whose runtime uses the shared execution
role — `per_agent_execution_roles` off, or an agent published while it was off and not
since — is listed as `NOT NARROWED`, with what to do (per-agent roles on, publish the
agent again), and a role that could not be read is listed as not read. While there is such
an agent, or while the switch is off, the command exits 1 and does not say "nothing to
change": it never reports as narrowed what it could not narrow. Its last sentence, when it
passes, says what it read — the roles' policies, the index's roles and mappings, the
sender entries — and that it does not measure what a search can learn on the index.

**Taking the agents' index roles away again.** Each one, and its mapping, is named after
its agent (`launchpad_memory_agent_<env>_<agent id>`) and maps that agent's one role ARN;
nothing an agent needs is mapped anywhere else. They go with the agent's role (agent
delete), and `memory_bootstrap.agent_access_ids` reads every one off the security API by
that name, so they can be removed without their agents: the operator's step removes the
ones whose agent is gone or no longer has a memory grant, and a release in which agents no
longer read the index removes them all the same way (`remove_agent_access` for each id) —
agents deployed before it then recall nothing until they are deployed again, without a
failed turn (the library is fail-soft). Tests: `tests/test_memory_agent_scope.py` (the policy by a
small IAM evaluation, the index role against a security API that answers like OpenSearch
2.19 — what a real engine does with that role a stand-in cannot say; it was measured on
a deployed environment, below), `tests/test_memory_extractor_sender.py`,
`tests/test_memory_access_narrow.py` (the roles exactly as release 1.0.11 wrote them).

**What stays possible.** Three things.

*Reading on the index is confined by the index's engine, as far as that engine does it.*
The index is one for the environment and every agent's role may search it; that a search
answers with the agent's own records only is OpenSearch's document-level security, not
IAM and not the platform. Measured on a deployed environment (engine OpenSearch 2.19,
service software `OpenSearch_2_19_R20261119-P1`, and again on a newly installed one at
`OpenSearch_2_19_R20261119-P2` with the same answers), from an own-code agent's process with
its own role: no record of another agent can be read and no other agent or user can be
listed — the requests known to step around document-level security are refused there by
the engine itself — but words that occur in other agents' records (with how often) and
the number of records in the whole index can still be probed, without whose they are or
which record. On an OpenSearch without the upstream fix the same role reads every agent's
records in full: that is a published defect of the engine, and nothing in the role can prevent it while the index is shared — so the
statement above holds for the service software it was measured on and has to be measured
again after the domain's service software changes; until then it is to be taken as not
holding. The upgrade checklist has the operator read the domain's version. The events in
S3 are not affected. Closing this needs agents off the index (recall through the
platform), which is not this change.

*One agent's process reads and writes the memory of ALL its own users*: the actor is
`<agent>__<person>` and the role is the agent's. That includes the
turn events themselves: they lie under the agent's own prefix, so its process can rewrite
an event of any of its users — the "user said" line too — before the extraction function
reads it, and the function writes the records from what it finds; and it can record
events, and have them extracted, under any name after `<agent id>__`. Closing that needs
the events out of the agent's reach (written by the platform), which is not this change. An agent invoked with
an actor that is not its own — a direct invoke outside the platform that names none (the
templates then say `default`), an A2A runtime deployed before it knew its id — runs without
memory: its role does not reach that actor.

*An agent on the shared execution role is not confined at all, and its long-term memory
stops.* With `per_agent_execution_roles` off every agent runs on the shared execution
role, and an agent published while it was off stays on it until it is published again.
That role keeps the whole store and the read-write role of the index. And the extraction
function acts on no message it sends — one entry registers one role for one agent — so
the messages are redelivered into the dead-letter queue and such an agent's long-term
memory is no longer written, without a failed turn. The switch is on by default and the
deployment guide does not set it; the operator's step lists the agents concerned (above).

## A person's memory goes with the account

The actor's second half is the person's user NAME, and a name can be applied for again
once its account is deleted. `DELETE /api/users/{id}` therefore removes, after the account
row is gone, what every agent remembers about the person (`services/person_memory.purge`):
the objects under each `<agent id>__<user name>` actor and the records of those actors —
by exact actor, never by a prefix or a suffix (`…__bob` is also how `…__a__bob` ends), the
way a replay partition is deleted. The answer carries `memory: {actors, objects, records,
failed}`; what could not be removed is in `failed` (a step and an error code) and the
account stays deleted. A disabled account keeps its memory.
`sudo scripts/agent-memory.sh unowned` lists — and deletes nothing — the memory filed
under a user name no account has (accounts deleted before this existed, agents deleted
since); `agent-memory.sh forget --user-name <name>` lists what one such name holds and,
with `--apply`, deletes it — refused while an account of that name exists. Tests:
`tests/test_person_memory.py`.

## Replay partitions

Not every partition under `<agent_id>__` is a person's. A replay the platform starts — an
evaluation run's dataset, a canary's traffic, an optimiser's rollouts — runs each replayed
session under `<agent_id>__replay-<16 hex of the job id>-<runtime session id>`
(`services/strands_eval/replay_partition.replay_actor`, the one rule; the evaluation worker
derives it, no request names it). `memory_backend.is_replay_actor(actor_id)` tells one by
shape.

- **Readers.** `decode_actor` reads it like any scoped actor (`agent_id`, `human_actor` =
  `replay-…`). A member is never shown one: no user name can equal that human part (≥ 57
  characters against ≤ 32), so `_Hidden._foreign` hides it like another person's actor; an
  administrator sees it in `GET /api/memory/actors` while it exists. The observability
  session lookup skips replay partitions when it tries an agent's actors for a session's
  turns (a replay's transcript comes from the content logs).
- **Lifetime.** `services/replay_memory.purge_jobs(workspace, agent_id, job_ids)` — at the
  job's terminal state and again after `SETTLE_DELAYS_S` (120 s, 600 s) — deletes what a
  job's replay partitions hold in the store the agent's spec pins NOW (else the default; a
  store an earlier version pinned is not looked at). `purge_scope(workspace, scope,
  store_id)` refuses anything that is not a `replay_scope`, lists the S3 keys under
  `<prefix>/<store>/<scope>` and asks each index (a `terms` aggregation, `size: 0`) which
  partitions it holds under the scope; it then deletes — the S3 objects, the memory-index
  records and the `memory_extract` rows of the jobs index — only the partitions whose
  name `is_replay_actor`, each by its exact name (`terms`), with `conflicts=proceed` so a
  record the extractor is writing is skipped for a later pass. A partition under the
  prefix that is not a replay partition (a user name may begin like a job's prefix) is
  counted in `left`, logged and not touched. A job that fails ends the pass; the three
  passes walk the jobs as given, backwards, then from the middle, so one job that fails
  every time does not keep the others from being tried. The agent
  teardown (`<agent_id>__`) covers replay partitions as well.
- **The shared replay partitions** are the unscoped actors `launchpad-eval` and
  `launchpad-experiment-traffic`.
  `services/replay_memory_retired.retire(workspaces, log, delete=False)` — called by every
  bootstrap after the evaluation-worker stage; summary key `retired_replay_partitions`
  (`mode`, `partitions`, `found`, `deleted`, `refused`, `failed`, `skipped`) — counts what
  the two hold, by exact name, in every workspace row and managed store: the S3 keys under `<prefix>/<store>/<name>/` are listed, never
  fetched, and the two index queries are `size: 0`. One line per partition that holds
  something, one line in all when none does. It deletes (the same objects, the
  memory-index records and the `memory_extract` rows, by `term`) only with `delete=True`,
  which `bootstrap.retire_shared_replay_partitions` passes only when the bootstrap's own
  environment has `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete` exactly
  (`delete_requested`: unset, empty, another case or any other value lists; a wrong value
  is named in a line). The variable is not a settings field. `scripts/host-update.sh`
  hands its environment to the bootstrap step unchanged, so
  `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete host-update.sh …` is the run that deletes. The
  host's env file must not carry it — it is loaded into every update — and
  `host-update.sh` refuses in preflight while it does (`deploy.md` §8.1). A name a `users`
  row or the built-in administrator carries is never deleted.

Contract: `users-and-ownership.md` §7 ("Replays the platform starts").

## `GET /events` answers for a conversation's own id

With the principal carrier on (`policy_gateway_interceptor`), a conversation's turns run in
derived per-principal runtime sessions (`lpp-…`, `services/runtime_sessions.py`), so its
short-term events are stored under those ids — not under the id the Chat page and the ledger
know the conversation by. The Chat page's memory rail folds them in, and its link to the
Memory page (`/v2/memory?tab=short-term&actor=…&session=<conversation id>`) names the
conversation's id.

`GET /api/memory/events?actor_id=&session_id=` therefore reads, in order, the id it was
given and — when that id names a console conversation — the conversation's derived runtime
sessions of the actor's agent, oldest first (`routers/memory._event_sessions`, through
`runtime_sessions.runtime_sessions_for` and its viewer rules). A derived id asked for by
itself reads that one session, and a session with no derived one is read as it is
(the store's `next_token` passed through). When several sessions are read, a page never mixes
two of them and `next_token` is `src:<index>:<the store's token>`; a token without the
prefix belongs to the first session; a chained token that names no session of the read is
`400 memory.invalid_page_token`. `GET /sessions` already names the conversation of a derived
row (`conversation_session_id`); the console marks that row for either id and links it back
to the conversation.

Whose conversation it is stays the one rule of `services/session_visibility.py`: a
conversation somebody else opened — by its own id or by one of its derived sessions, with
any actor — is `404 memory.actor_not_found` before the store is asked, also for a member
naming their OWN actor with another member's session id. Tests:
`tests/test_memory_conversation_events.py`.

## Contract notes

- `list_events()["items"]` **AgentCore-shaped** — `SelfHostedMemoryBackend._event_item`
  returns both the AgentCore keys (`eventTimestamp`, `eventId`,
  `payload[].conversational.{role, content.text}`, consumed by
  `observability.session_transcript`) **and** the console keys the frontend's
  `ShortTermTab` reads (`event_id`, `at`, `branch`, `metadata`, and per payload part
  `kind`, `role`, `text`, `parts`, `blob_bytes`) — a hybrid shape. Pages are
  `{items, next_token}` with S3 `ContinuationToken`s passed straight through.
- `decode_actor` contract — `list_actors` items carry `actor_id`,
  `human_actor`, `agent_id`, `scoped` exactly as this helper produces them.
- `memory_id` = a `memory_stores.memory_id` value; the bootstrap stages
  (`memory_bootstrap.py` for the hub, `workspace_bootstrap.py::_stage_memory` per
  workspace) write `workspace.resources["memory_id"]`, read back by
  `memory_selfhosted.substrate_for`/`has_substrate` (not `memory_id_or_none`, which
  remains available for any caller that wants the raw resource value without the
  503-raising substrate resolution).
- **Ledger-guard order** — `routers/memory_resources.py` runs
  `memory_ownership.require_managed(...)` ahead of every `_guard(memory_backend
  .get_backend()...)` call, so a 404/409 on an unknown/conflicting resource precedes
  the 503 a missing backend or substrate would otherwise raise.
- `retrieve_records` is `decode_record_text`-compatible — `_record()` builds `text` /
  `structured` / `raw_text` through `decode_record_text(hit["text"])`, and
  `retrieve_records` is a thin wrapper over `search_records(...)["items"]`.

## Substrate bootstrap: transient retry and the post-failure probe

`memory_unavailable_reason` is a **persisted verdict**: `workspace_has_shared_memory()`
requires it empty, so a non-empty value makes the workspace count as having no shared
memory (a proposal's `memory: workspace` is then invalid) until the next bootstrap. Two
rules keep a transient OpenSearch hiccup from becoming that verdict:

- **Retry inside the funnel.** `aws_clients.opensearch_http(ctx, endpoint, *,
  attempts=3)` is the only place the urllib3 pool is built. The pool parameters are
  `OpenSearchHttp.__init__`'s defaults (5 s connect / 30 s read timeout, `retries=False`);
  the retry is the `opensearch_retry.RetryingHttp` wrapper around it. The
  wrapper re-issues a request on a urllib3 timeout / connection / protocol error or an
  HTTP 429, 502, 503, 504, sleeping 1 s then 2 s (exponential from 1 s); non-transient
  statuses (400/403/404/409) surface at once. Every hub-side substrate call (index
  HEAD/PUT, FGAC security GET/PUT, document PUT/GET/DELETE by id, search,
  delete-by-query) is idempotent, so the repeat is safe; only the extractor Lambda bulks,
  and it does not go through the wrapper. The policy lives hub-side only, not in the
  mirrored `opensearch_http.py` core.
  - **Per-caller tiers (attempts × read timeout).** Both `attempts` and `read_timeout`
    are part of the funnel's cache key (`aws_clients.opensearch_http(ctx, endpoint, *,
    attempts=3, read_timeout=30.0)`); the constants live next to each other in
    `services/opensearch_retry.py`. The urllib3 pool's 5 s connect timeout is common to
    every tier. (The read-timeout dimension is there because a 30 s read timeout on a
    console poll turns a busy t3.small node into a 34 s stall.)

    | caller | attempts | read timeout | worst case on a dead/busy domain |
    |---|---|---|---|
    | bootstrap stages (`services/bootstrap.py`, `workspace_bootstrap.py`) — index/FGAC setup, the post-failure probe | `DEFAULT_ATTEMPTS = 3` | funnel default `OPENSEARCH_READ_TIMEOUT_SECONDS = 30` (what the FGAC security API on a t3.small can take) | ≈ 3 × 30 s + 1 s + 2 s ≈ 93 s |
    | console request threads — `SelfHostedMemoryBackend._os` (every `/api/memory` read) | `INTERACTIVE_ATTEMPTS = 2` | `INTERACTIVE_READ_TIMEOUT_SECONDS = 10` | ≈ 2 × 10 s + 1 s ≈ 21 s |
    | `purge_agent_records` (agent teardown's `_delete_by_query`) | `INTERACTIVE_ATTEMPTS = 2` | funnel default 30 s — a purge is not a poll and may legitimately outlast a search | ≈ 2 × 30 s + 1 s ≈ 61 s |

  - **Retries are logged.** The funnel wires `RetryingHttp.log` to
    `logging.getLogger("app.services.opensearch_retry").warning`: one WARNING per retry
    with method, URL, failure type and attempt — never a request or response body.
- **Probe before degrading.** When `ensure_memory_substrate` still raises, the hub
  bootstrap memory stage (`services/bootstrap.py`) runs
  `memory_bootstrap.probe_memory_substrate(os_http)`: healthy ⇔ `_cluster/health` is
  `green` or `yellow` **and** the three fixed indices exist **and** the FGAC security role
  GET answers with the role present **and** the FGAC role mapping GET answers with the
  mapping present — everything the stage provisions (never raises; failures report the
  exception type only). Probe passes ⇒ the stage writes `memory_unavailable_reason`
  **empty** — the same verdict a successful stage gives, so a stale reason left by an
  earlier failure is cleared rather than kept — and prints
  `memory stage WARN: cleared stale memory_unavailable_reason='…' (substrate healthy,
  provisioning step skipped: <ErrorType>; probe: …)` (or `memory stage WARN:
  memory_unavailable_reason stays empty (…)` when it already was), and sets
  `memory_summary["warning"]`, which `scripts/bootstrap.py` shows as a
  `memory stage WARN` row. Probe fails ⇒ the reason is recorded
  (`OpenSearch FGAC provisioning failed (<ErrorType>)`, probe detail — e.g.
  `missing indices: …` or `role mapping … absent` — appended to the log line). The
  per-workspace `_stage_memory` does not probe (it fails the workspace bootstrap loudly
  rather than degrading) but has the retry through the same funnel.

## Fixed indices: race-safe ensure

`ensure_memory_substrate` creates the three fixed indices through
`app/services/opensearch_ensure.py::ensure_index`, the hub-side wrapper that closes the
core's HEAD → PUT create race: an index another creator made first counts as **reused**
when its live mapping is compatible with the requested body (same property types, same
`knn_vector` dimension/engine/space/name, `index.knn` on), and fails the stage with
`IndexIncompatible` (an `OpenSearchError`, 409, `.problems`) when it is not. The wrapper
is hub-only: the extractor Lambda and the runtime never create indices, so the core
module and its two mirrors do not carry it. The rule is spelled
out in the docstring of `services/opensearch_ensure.py`.

## Error codes

| Code | Status | Raised by |
|---|---|---|
| `memory.not_provisioned` | 503 | `substrate_for(ws)` — the workspace has no `memory_os_endpoint`/`memory_id` |
| `memory.not_found` | 404 | `NotFoundError` from `_store`/`update_memory_resource`/`delete_memory_resource`, or `mapped_opensearch_error` on an OpenSearch 404 |
| `memory.name_exists` | 409 | `create_memory_resource` — duplicate store name in the workspace |
| `memory.unknown_strategy` | 422 | `create_memory_resource` — a strategy id outside the fixed catalog below |
| `memory.default_protected` | 409 | `delete_memory_resource` on the workspace's default store |
| `memory.record_forbidden` | 403 | `DELETE /api/memory/records/{record_id}` by a member for an unscoped actor (one the platform did not write for a person) — decided before the backend is called; another person's actor is 404 `memory.actor_not_found` first |
| `memory.backend_unavailable` | 503 | `mapped_opensearch_error` — the OpenSearch domain itself is throttling (429) or unhealthy (5xx) |
| `memory.unavailable` | 502 | the routers' `_guard` fallback (`routers/memory._unavailable`, shared by `memory_resources` and the chat memory rail) for a failure neither `mapped_aws_error` nor `mapped_opensearch_error` translates — an OpenSearch 403 / 400, a transport failure. The message is STATIC (`memory lookup failed` / `memory operation failed`) and `detail.error_type` names the exception type; the redacted line (type + status / error code, `app.core.errors.redacted_error`) goes to the `launchpad.memory` log. `str(exc)` is never the message: for an IAM 403 it is the raw body with the instance role ARN |

## Strategy catalog (fixed in v1)

| `strategy_id` | `type` | Namespace template | Extracted? |
|---|---|---|---|
| `semantic` | `SEMANTIC` | `/facts/{actorId}` | yes |
| `user_preference` | `USER_PREFERENCE` | `/preferences/{actorId}` | yes |
| `summarization` | `SUMMARIZATION` | `/summaries/{actorId}/{sessionId}` | yes |

No store can register a strategy outside this table (`create_memory_resource` 422s on
an unknown id); the catalog itself is not configurable per store beyond picking a
subset of these three. A store row that lists a strategy outside the catalog (an
`episodic` entry, `CUSTOM`, `/episodes/{actorId}/{sessionId}`) loads with the
entry ignored (`_row_to_dict` logs one `ignoring stored strategies outside the catalog`
line).

## Embedding model

`SelfHostedMemoryBackend._embedder()`
calls `services/embedding_backend.build_embedder()`, which follows the model registry's
**active embedding row** (`schemas.agent.active_embedding()`; none until an administrator
registers one) — an `OpenAIEmbedder` on the row's gateway endpoint
(key via `aws_clients.provider_api_key`). The memory index is created with the row's k-NN
`dimension` (`memory_bootstrap.fixed_indices()` → `embedding_backend.vector_index_body`),
and every `memory_extract` SQS message carries the row as `embedding: {model_id, kind,
base_url, api_model_name, credential_provider, dimension, max_chars, provider,
model_region, catalog_version}` so the extractor Lambda embeds with the same model
(`handler.embedder_for`). Changing the row while the memory index holds
documents is refused by the registry with 409 `embedding.reindex_required` (see
`model-registry.md` §10). The
injected `embedder` seam of the backend constructor keeps the hermetic tests on
`FakeEmbedder`.

## Merge strategy (v2)

The merge works inside the three-strategy catalogue above. A record without the merge
fields is read as ACTIVE (see "Record fields of the merge" below).

**Unanswered turns.** An event is extracted only when it has non-empty
`ASSISTANT` text (`handler.has_assistant_answer`). This guard is deterministic and runs before
any model call. An event without such text gets a job `SKIPPED` with
`skip_reason: "no assistant answer in the turn (failed or empty) — nothing to extract"`, and
no fact, preference or summary record is written. Earlier unanswered events in the context
window are also left out of the transcript, so the model is never given a bare question.
Every extraction prompt (facts, preferences, the session summary, the rolling actor summary)
carries the same rule: record only what the conversation, or the summaries, say. The model
must never answer the user's questions itself, and must never add facts, figures or outside
knowledge that nobody stated. The runtime side of the rule (no event for a failed turn) is in
`memory-runtime.md` §3.

**Turns their sender stopped.** An answer finished while the console was ending a
stopped turn's environment has an event like any other, and nobody saw its end. While the
console ends the environment it keeps a mark beside the session's events,
`…/session_<id>/stopping.json` `{"cut", "until"}`; afterwards it removes what was written
from `cut` on, the event included, and then the mark (`app/services/stopped_record.py`,
`assistant-turns.md` §8.6). The function reads the mark before any work
(`handler._stop_in_flight`): an event whose own time is at or after `cut`, while the mark
is there and `until` has not passed, is not extracted — the job is `SKIPPED` with
`skip_code: "turn_stopped"` and the message is REDELIVERED (`TurnStopped`, a
`RetryableError`), never acknowledged. On redelivery the event is gone (acknowledged; the
job stays `SKIPPED`, it is not a failure) or was kept (extracted as usual, the skip fields
cleared). An event from before `cut` — an earlier turn still in the queue — is extracted at
once; a mark that ran out, cannot be parsed or may not be read (403) changes nothing, and
any other S3 failure reading it has the message redelivered. Tests:
`tests/test_memory_extractor_stopped_turn.py`.

**Extraction with operation intent** (`backend/lambdas/memory_extractor/handler.py`). For
`/facts/{actorId}` and `/preferences/{actorId}` the extractor first retrieves the actor's
8 nearest ACTIVE records by similarity to the transcript and sends them to the model as
`EXISTING` candidates with short aliases (`c1`…`c8`). The model answers one operation per
item: `{op, target_id, confidence, …fields}`. A bare string or an object without `op` is read as
`add`. Each operation then goes through this table:

| condition (checked in order) | result |
|---|---|
| `op = noop` | nothing written (`counts.noops`) |
| `op = delete` with a candidate target and `confidence ≥ 0.6` | target gets `deleted_at` (soft); never a hard delete |
| `op = delete` otherwise (no candidate target, confidence < 0.6, or **no stated confidence** — an absent value reads as 0 for `delete` only) | ignored with a job warning (`counts.noops`) |
| nearest active record at cosine `≥ 0.92` | duplicate, nothing written, whatever the op |
| `op = update / supersede` without a candidate target | treated as `add` |
| `op = update` | target's text + embedding rewritten in place: same id, `created_at` kept, `updated_at` bumped |
| `op = supersede` | new record (`supersedes: [target]`); target gets `superseded_by`, `superseded_at` — both documents in ONE `_bulk` request (below) |
| `op = add` (cosine `0.75–0.92` included: the model decided) | new record |

**The supersede pair is one request.** The successor and the retired
target are written by a single `_bulk` call (`index` action for both: the candidate hit carries
the target's full source, embedding included, so the retired copy is a lossless re-index). The
invariant the index scan checks — a record named in a `supersedes` list carries `superseded_by`
— therefore never depends on a second write landing: a fault on the request, or a process death
around it, leaves the index exactly as it was (the job is FAILED with the exception type and
SQS redelivers the event), and a partial item-level failure inside the bulk answer is an
`OpenSearchError` the extractor retries the same way. Were the pair a `put_doc`
followed by an `update_doc`, a 503 between the two would leave both records ACTIVE, and a redelivery
would NOT repair it: on replay the successor is the nearest active record, the op is
deduped, and the original would stay active for good. The duplicate branch therefore finishes a
half-written pair it meets (`_finish_half_written_supersede`): when the record a text dedupes
against lists a still-ACTIVE record in its `supersedes`, that record is retired under it
(`superseded_by` / `superseded_at`; `counts.supersedes` +1), so a replay — whatever the model
names: the original, the successor, nothing — converges to exactly one active record. Only a
record the successor already claims is touched; a near-duplicate of an unrelated record keeps
the table's "duplicate, nothing written" rule.
The consolidate pass writes its merged record and then retires each member with one
`update_doc` per member (the members come from a search without their embeddings, so they are
not re-indexed).

**The dedupe decision is a strong read.** The candidate read before the
model call and the nearest-record check before a write are k-NN searches, and OpenSearch search
is near-real-time: a record written with `refresh=False` is invisible until the next refresh of
its segment. The extractor refreshes the memory index once at the end of every event, which
covers SEQUENTIAL extractions of one actor; two extractions of the same actor running at the
same time (SQS delivers each turn as its own message and the Lambda scales out) could both read
an index without the other's write and both add — two ACTIVE records at cosine ≥ 0.92. So
the extractor issues one `POST /<memory index>/_refresh` right before the
nearest-record re-check of every item that writes (`add` / `update` / `supersede`), so every
write that has LANDED is visible to the decision — the stale candidate read is tolerated (the
model may name no target: the op degrades to `add`, and the re-check then finds the duplicate).
Cost: at most `2 × MAX_ITEMS_PER_STRATEGY` refreshes per event on a small index.

*Not implemented: per-actor serialisation.* The remaining window is a write that lands between the
re-check and our own write — a true race only per-actor serialisation closes. It would take
this: the extraction queue becomes a FIFO queue (`<name>.fifo`,
content-based deduplication off, `MessageGroupId = actor_id`, `MessageDeduplicationId =
event_key`) so SQS hands the Lambda one in-flight message per actor while any number of actors
run in parallel; `memory_selfhosted.put_event` sets the two attributes, the memory stack renames
the queue (a standard queue cannot be converted — bootstrap must create the new one and the
EC2 template's `MemoryQueueSend` statement, the Lambda event source and `config/launchpad.yaml`
follow), and the Lambda's `report_batch_item_failures` keeps working (a FIFO batch stops at the
first failed item of a group). Reserved concurrency 1
on the Lambda would serialise everything, not per actor, and is not the design.

**Extractor failure classification.** `lambda_handler` acks and drops a
message only when its CONTENT was unusable (bad JSON, unknown kind, `DroppedMessage`: the
resource is gone); every infrastructure failure is reported in `batchItemFailures` so SQS
redelivers it (three receives, then the DLQ). The job row in the jobs index is bookkeeping,
not the outcome: a jobs-index fault BEFORE any work (the idempotency read, the `IN_PROGRESS` /
`SKIPPED` upsert) is a `RetryableError`; the `FAILED` write next to a retry and the terminal
`COMPLETED` / `COMPLETE` write after every record is in the index are fail-soft (`_job_soft`:
one WARNING line with the exception type, the row left stale rather than the extraction
re-run for bookkeeping — a job the console shows `IN_PROGRESS` long after its session is the
trace of such a write). As a belt, a raw `OpenSearchError` 429 / 502 / 503 / 504, a urllib3 /
socket failure or a botocore throttle / timeout that still escapes a processor is classified
`retry`, never `poison`: otherwise one transient on the first bookkeeping write escapes
raw and the turn is silently dropped (`tests/property/test_memory_merge_properties.py`
"domain_wide" / "classification" / "belt").

**Output truncation and execution budget.** A reasoning model can spend a 2048-token
output budget and return no text (stop reason `max_tokens` / `length`) where a larger
budget ends the turn with a parseable array.

The extractor starts each model read at 2048 tokens and allows exactly one larger, 8192-token
read only for a stop reason of `max_tokens` / `length`. A truncated response is
discarded even if its text happens to be valid JSON. A parse error of a response that was
not truncated is a per-strategy warning (partial success) and does not trigger this retry.
Facts, preferences and summary model reads finish before any core memory operation is
applied. Persistent truncation records `FAILED` / `model_output_truncated` and remains a
retryable SQS failure; it is not silently acknowledged. A completed event remains idempotent.
The read-only retry never encloses memory writes. This does not make SQS delivery or
multi-record OpenSearch writes transactional or exactly-once; transport-failure
redelivery, deduplication and partial-write recovery apply as described above.

The extraction chat transport uses a 5 s connect timeout and a configurable read ceiling,
`LAUNCHPAD_EXTRACT_MODEL_READ_TIMEOUT_SECONDS` (CDK context
`extract_model_read_timeout_seconds`, range 1–120 s, default 120 s). The actual socket-read
timeout on each request is `min(configured ceiling, Lambda remaining seconds - 90 - 5)`.
When less than one second of read time remains, the request is not sent. Without a Lambda
context the configured ceiling applies. The chat transport uses
separate connect/read timeouts with retries disabled, and recalculates the remaining budget
after its one-time credential refresh. Embedding transport timeouts
are their own. Exhaustion during core preparation records `FAILED` / `extraction_deadline`
and returns the message to SQS.
Optional consolidation/rolling-summary work with insufficient budget is skipped with a
warning after the core records have been stored. It does not fail the core extraction.

The outer Lambda budget is **480 s**. Three initial reads at the default ceiling fit
within it: `3 × (5 + 120) + 90 = 465 s`; token retries compete for the same remaining time
and are not promised six full-length requests. The 120 s value is an allocation ceiling,
not a claim about a provider's p99 latency. Queue visibility is six times the fixed
Lambda timeout, 2880 s, with batch size one and no batching window.
This is a bounded model-call envelope, not a promise that arbitrarily slow embedding/
OpenSearch writes always finish in time.
AWS requires the function timeout not to exceed queue visibility and recommends the
six-times margin: [SQS event-source configuration](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html).

The diagnostics child logger emits only model identifier, attempt, token limit, normalized
stop reason, text length, numeric token usage and allocated read timeout; no raw model output, prompt, reasoning
or credentials. The model-request record retains the allocated budget even if the transport
fails before a response. A message-start record links SQS message/job IDs to the Lambda request ID,
so a subsequent platform timeout can be attributed without logging conversation content.

**Prompt size is a PERMANENT failure, fitted first, shrunk once.**
The transcript (`CONTEXT_EVENTS` = 4 earlier turns + the new one) is embedded whole for
candidate retrieval, and an embedding model caps its input (8192 tokens is common; CJK text
runs at about 1.1–1.5 tokens per character, so a cut by characters alone is not enough). A
400 the bytes themselves cause is not transient (`runtime_invoke.is_upstream_transient`
answers False for it) and must not be redelivered. So: (1) the
transcript is fitted to `MAX_PROMPT_CHARS` (`LAUNCHPAD_EXTRACT_MAX_PROMPT_CHARS`, default 6000)
BEFORE any model call — oldest context events dropped first, then the turn truncated with a
marker (`fit_transcript`; a `warnings` entry records it); (2) a size refusal that still gets
through (`is_input_too_long`: "too many input tokens" / "input too long" / "context length" …
from the embedding or the Converse call) shrinks the prompt ONCE — every context event dropped,
the turn halved, floor 400 chars — and retries the same call, the rest of the extraction then
runs on the shrunk transcript; (3) a refusal after that is `InputTooLongError`: the job is
`FAILED` with `failure_reason: input_too_long: <the model's message>` and `failure_code:
input_too_long`, the message is acknowledged and dropped (`outcome=dropped`, one WARNING) —
never a redelivery. Any other 400 `ValidationException` from a model call (an invalid model id)
is `failure_code: model_validation` — FAILED for the hub and
REDELIVERED towards the DLQ, not dropped (see below). Transient faults keep their redelivery. DLQ
depth is not surfaced on the memory status route: the hub's instance role holds
`sqs:SendMessage` only (`infra/ec2/launchpad-cn-ec2.yaml`), and a read would need a new grant.
Tests: `tests/test_memory_extractor.py::test_a_size_refusal_is_permanent_and_the_shared_predicate_does_not_call_it_transient`,
`…::test_fit_transcript_drops_the_oldest_context_first_then_truncates_the_turn`,
`…::test_the_transcript_is_fitted_to_the_budget_before_any_model_call`,
`…::test_a_size_refusal_shrinks_the_prompt_once_and_the_extraction_completes`,
`…::test_a_size_refusal_after_the_shrink_is_failed_with_the_reason_and_dropped_not_retried`,
`…::test_a_size_refusal_from_the_extraction_model_is_shrunk_too`,
`…::test_another_model_validation_error_is_failed_and_redelivered_not_dropped`.

**The extraction model is the `memory_extract` role's (Settings field `memory_extract_model_id`).** `create_turn_event` adds an
`extract_model` block to the `memory_extract` message — `embedding_backend.extract_model_block()`:
the role's catalog row in the `message_block` shape minus the embedding fields
(`{model_id, kind, base_url, api_model_name, credential_provider, provider, model_region,
catalog_version, temperature}` — `temperature` is explained below); the block is OMITTED when the Settings field is absent
(read with `getattr`) or names no catalog row. The Lambda's `chat_model_for(body, deps)`
turns it into the message's chat model: an
OpenAI-compatible row (the only kind) → `OpenAIChat` (`POST {base_url}/chat/completions`, the row's own Identity
provider through `resolve_bearer`, cached per block for the container's life, the `embedder_for`
pattern); no block → the message fails with a line that names the role (nothing is built in
to fall back to). Every extraction call (`facts`, `preferences`, `summary`,
`consolidate`, `actor summary`) goes through `_chat(deps).converse_text`, and the size
handling wraps whichever model runs. Tests: `tests/test_memory_selfhosted.py::
test_the_memory_extract_message_carries_the_roles_extraction_model`;
`tests/test_memory_extractor.py::test_the_extraction_model_comes_from_the_message_block_and_nothing_is_built_in`,
`…::test_an_openai_compatible_extraction_row_goes_through_its_own_provider`,
`…::test_a_size_refusal_from_the_extraction_model_is_shrunk_too`.

**Temperature follows the row's capability.** `extract_model_block()` carries
`temperature: bool(row.temperature)`, the catalog row's capability (True unless the row says
otherwise). `OpenAIChat` sends `temperature: 0` only when the block says True. A block
without the key sends none. A model that takes no temperature field would otherwise refuse
every extraction of a role pointed at it. One retry covers a wrong row: a 400 whose text names
the field (`is_temperature_rejection`, for example "Unsupported parameter: 'temperature'") is
retried ONCE without it before any classification (`_with_temperature_fallback`). The chat
object remembers the downgrade for the container's life and logs one WARNING line. Tests:
`tests/test_memory_selfhosted.py::test_the_extract_model_block_carries_the_rows_temperature_capability`;
`tests/test_memory_extractor.py::test_openai_chat_sends_temperature_only_when_the_block_says_so`,
`…::test_the_temperature_retry_happens_exactly_once_before_classification`,
`…::test_an_openai_400_naming_temperature_is_retried_once_without_it`,
`…::test_a_400_not_about_temperature_is_not_retried_and_the_size_classifier_reads_the_body`.

**The Runtime's own messages carry the block too.** `deployer/environment.runtime_environment`
writes `LAUNCHPAD_MEMORY_EXTRACT_MODEL` (compact JSON of `extract_model_block()`,
`memory_support.ENV_MEMORY_EXTRACT_MODEL`, one of `PLATFORM_ENV_KEYS`) wherever it writes the
queue URL. The rendered memory library's `LaunchpadMemoryHook` forwards it parsed as
`extract_model` (`_memory_env()["extract_model"]`). When the value is absent, unparseable or
has no `model_id`, the message omits the block, and the Lambda fails that message with a line
that names the role: nothing is built in to fall back to. The value is baked in at deploy:
**a `memory_extract` role change reaches an agent on its next redeploy; hub-side messages
(`create_turn_event`) follow the role immediately.** The Lambda never calls the hub. Contract:
`memory-runtime.md` §2. Tests:
`tests/test_runtime_environment.py::test_the_extract_model_block_rides_with_the_queue_url_and_is_absent_without_a_row`,
`tests/test_memory_runtime.py::test_after_invocation_sends_the_deployed_extract_model_block`,
`…::test_after_invocation_omits_extract_model_without_a_usable_env_value`.

**A `model_validation` outcome is FAILED and redelivered, never dropped.** A 400 the
request caused (an invalid model id, a capability the catalog row got wrong, a
provider refusing the request after the temperature retry) is not acknowledged like a size
refusal: the message would vanish with nothing outside the jobs index
saying so. `process_memory_extract` writes the job `FAILED` / `failure_code:
model_validation` / `failure_reason: model_validation: <text>` (the hub's extraction-jobs view
shows it), then raises `ModelValidationFailure` (a `RetryableError`): the receive is reported in
`batchItemFailures`, SQS redelivers and the message reaches the DLQ after `maxReceiveCount`,
and every receive logs ONE structured WARNING line `… outcome=failed_permanent …
detail=reason=model_validation model=<extraction model id> error=<provider text>`. The poison
path stays for `input_too_long` (genuinely permanent after the shrink retry) and for unknown
kinds / unparseable bodies. Tests:
`tests/test_memory_extractor.py::test_another_model_validation_error_is_failed_and_redelivered_not_dropped`,
`…::test_an_openai_compatible_4xx_is_permanent_like_the_bedrock_validation_error`,
`…::test_a_401_that_survives_the_re_resolution_is_permanent`.

**Record fields of the merge** (all optional; `opensearch_http.MEMORY_RECORD_V2_PROPERTIES`):
`updated_at` (date), `confidence` (float), `superseded_by` / `supersedes` (keyword),
`superseded_at` / `deleted_at` / `expired_at` (date), `last_op` (keyword:
`add|update|supersede|delete|consolidate`). A document without them is ACTIVE with
confidence 1.0 and timestamp `created_at` (epoch when absent). The mapping is extended in
place by `opensearch_ensure.ensure_mapping` from `memory_bootstrap.ensure_memory_substrate`
on a reused memory index. It is idempotent, makes no second PUT, and never reindexes.

**Recall.** `search_records` / `retrieve_records` and the runtime library over-fetch
`min(4 × top_k, 20)` k-NN hits with their embeddings. They drop superseded, deleted and
expired hits and rank by `cosine × 0.5^(age_days / half_life) × max(confidence, 0.5)`.
Age counts from `updated_at`, else `created_at`. `score` on a search hit is this recall
score and `similarity` is the raw cosine. `list_records` and the Chat rail
(`session_memory_summary`) hide inactive records. `list_records(…, include_superseded=True)`
shows them, and every record item carries the op-history fields plus `active`.

**Per-store settings** (`memory_stores.merge_settings` JSON, NULL = defaults; detail
`merge` block; create / update `merge` body, partial, `null` resets one knob). On create the
console omits every knob left empty and sends no `merge` block at all when all five are at
their defaults; on edit a cleared nullable knob is sent as `null`:

| knob | default | bounds | effect |
|---|---|---|---|
| `recall_half_life_days` | 90 | 1–3650 | recall recency decay |
| `max_facts_per_actor` | 200 | 10–10000 | consolidation trigger for `/facts/{actorId}` |
| `max_preferences_per_actor` | 100 | 10–10000 | consolidation trigger for `/preferences/{actorId}` |
| `long_term_ttl_days` | `null` (keep) | 7–3650 | soft TTL |
| `actor_summary_interval` | 1 | 1–100 | rolling actor summary cadence (recall also reads the per-session summaries directly) |

The `memory_extract` SQS message carries the store's knobs as `merge`. Agents get
`LAUNCHPAD_MEMORY_HALF_LIFE_DAYS` / `LAUNCHPAD_MEMORY_TTL_DAYS` only when those differ from
the defaults (`memory_selfhosted.recall_env_for`). A changed half-life or TTL therefore
reaches an existing agent at its next deploy, while the hub applies it at once.

**Cap and re-summarization.** After the strategies run, a namespace holding more ACTIVE
records than its cap gets one consolidation pass. The pass takes the oldest
`min(20, max(4, 2 × overflow))` records and asks the model to merge related ones
(`{text, merges: [ids], confidence}`). Each group of two or more becomes one `consolidate`
record that supersedes its members. Single-member groups, unknown ids and reused ids are
ignored. The pass is bounded to one per event, so a namespace far over its cap converges
over several extractions.

**TTL.** With `long_term_ttl_days` set, the hub hides older records on read through a range
filter on `updated_at` / `created_at`, with no write. The extractor marks up to 50 such
records of the actor `expired_at` per event. The actor summary is never expired.

**Rolling actor summary.** On every `actor_summary_interval`-th completed extraction of an
actor, the extractor rewrites `/summaries/{actorId}/_actor`. Its id is
`summary_record_id(store, namespace)` and its `metadata.kind` is `actor_summary`. The text
comes from the newest ≤ 10 session summaries and is capped at 150 words. The runtime's
`recall_context` appends it as one line.

**Not done in v2.** Consolidation clusters by age, not by an embedding clustering or by
recall counts: the substrate keeps no per-record recall statistics. Superseded records are
kept forever as history; only the existing record delete and agent purge remove them.

**The record delete unlinks.** `DELETE /api/memory/records/{id}`
of a record inside a history chain never leaves a dangling link: in the same operation the
successor (`superseded_by`) drops the id from its `supersedes`; each predecessor
(`supersedes[]`) is re-pointed at the successor when there is one (`superseded_by =
successor`, which gains it in `supersedes` — the chain stays connected, the predecessor stays
retired); when the deleted record was the chain's head, exactly one predecessor — the newest by
`record_timestamp` (`updated_at`, else `created_at`) — has `superseded_by` / `superseded_at`
cleared and reads active again (the fact that retired it is gone; nothing is re-extracted), and
the other predecessors are re-pointed at it (`superseded_by` = the newest, which gains them in
`supersedes`): a consolidate's members are near-duplicates by construction, so freeing them all
would break "no two ACTIVE records at cosine ≥ the dedupe threshold". Nothing else about a neighbour changes; a neighbour id that no longer resolves is
skipped. **A failed delete changes nothing:** the neighbours are
unlinked first and the document deleted second (a retry after a failed delete still finds the
record and re-runs the idempotent unlink); when `delete_doc` fails — the member sees the mapped
503 / 502 — `_relink_history` re-indexes every neighbour exactly as the unlink had read it, so
the head's revived predecessor is retired again next to the head that retired it and the index
is as it was before the call. The re-link is best-effort (a neighbour it cannot reach is one
WARNING line, id + exception type); the member's retry heals it because the record is still
there. Tests: `tests/test_memory_record_delete.py` (head / middle / tail /
consolidate / already-dangling / no-chain / the console route / the failed delete re-links),
`tests/property/test_memory_delete_unlink_properties.py` (any record of any chain shape, with
consolidate members at cosine ≥ 0.95: the index scan — dangling links AND the dedupe invariant —
is clean, exactly one predecessor comes back active in the head case, and only the link fields
of the direct neighbours changed),
graph `memory_record.api_delete_superseded`.
