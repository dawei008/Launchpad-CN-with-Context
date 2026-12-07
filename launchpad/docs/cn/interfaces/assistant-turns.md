# Detached turns — the Chat playground

Contract for the Chat playground's *turns*: a turn is a server-side unit of work, independent of any
connection.
Code: `backend/app/services/live_turns.py` (the shared buffer / registry / batcher / ledger tail /
streaming response), `backend/app/services/chat_turns.py`, `backend/app/routers/chat.py`,
`frontend/src/lib/turn-link.ts` (the reconnecting stream driver), `frontend/src/lib/chat-turn.ts`.

Code and tests cite this file by its name and its section numbers (§4, §8.2, §8.3, §8.5), so
neither changes.

## 1. Why

A turn can take minutes. If the turn's producer lived and died with the SSE response, a closed
browser connection (phone screen lock, app backgrounded, workspace scope change, reload) would give
the response generator `GeneratorExit`: the partial answer would be saved as it stood and the member
would have to resend and wait again.

So a turn is a server-side unit of work, independent of any connection.

## 2. Lifecycle

```
POST (start the turn) ──► start_turn() ──► LiveTurn (registry, one per key)
                                    │  driver thread iterates the producer
                                    │  every event → seq (1, 2, …) → in-memory buffer
                                    │                              → the turn's event log
                                    ▼
      subscribers: the POST response (from seq 0) · GET …/turns/{turn}/stream?from=<seq>
```

What `services/live_turns.py` gives every kind of turn (the chat key, claim, producer, transcript
and sweep are §8.2):

* **One live turn per key** — `LiveTurnRegistry` refuses a second start for the same key; the
  durable claim on the domain's own row covers another process and a restart.
* **Producer** — a driver thread iterates the producer to its end. Each non-heartbeat event is
  stamped with a monotonic `seq` (per turn, starting at 1), published to the `LiveTurn` buffer
  (condition variable) and appended to the turn's event log — batched at most every
  `EVENT_FLUSH_S` (1 s) while only deltas arrive, immediately for any other event and for the
  terminal one (`EventLogBatcher`). **The terminal event is durable before the claim is released.**
* **States** (`live_turn.state`): `running` → `finishing` (the upstream stream ended; the reply
  is being persisted) → gone (`live_turn: null`).
* **Subscribers** — `LiveTurn.subscribe(after)` yields buffered events with `seq > after`, then
  live ones, a `heartbeat` whenever nothing arrived for `HEARTBEAT_S`; the terminal event is
  handed out only once the turn is finalized (claim released, upstream closed) so a reader that
  saw `done` may rely on the ledger. Closing a subscriber (client gone, `GeneratorExit`) closes
  the subscription only. **Pre-`meta` window:** the registry never matches a live run whose
  turn number is not published yet (between the start and the claim); it waits for `meta` up to
  `HEARTBEAT_S`, then compares. A reattach to turn N racing a just-started N+1 therefore takes
  the ledger path and ends on N's own terminal event — it never tails N+1.
* **Interrupted** — only the producer's own failure or a dead process ends a turn early. A claim
  found at boot belongs to a dead process: the startup sweep finalizes it from the event log and
  appends a terminal `error {"message": "interrupted"}` event so a reattaching client sees the
  turn end. **Never resumed blind.**

## 3. Endpoints

The Chat playground's routes are in §8.3.

## 4. Events and `seq`

`seq` is assigned by the single producer; it is unique per turn and contiguous from 1.
`heartbeat` frames are SSE comments (`: keep-alive`) and never get a `seq`.

SSE frame: `id: 7\nevent: delta\ndata: {"text": "…"}\n\n`.

The terminal `error` event's data is the envelope `{code, message, detail}` (the console
renders `apiErrors.<code>`, else the `message`): an `AppError` as it is, and for anything else
the platform sentence `services/turn_errors.turn_failure` gives it — never the exception's
text (the table is in api.md "What the sender of a turn is told"). When the
upstream stream ended on the AgentCore SDK's terminal error frame (`{"error", "error_type",
"message"}` — a model timeout, throttle or validation error after a tool step)
the code is `agent.runtime_error`, the `message` names the `error_type` and `detail` is
`{error_type, transient}`: the class of the cause is on the screen, what the frame said is in
the backend log. The one event without a code is the driver's `{"message": "interrupted"}`.

## 5. Client contract (`frontend/src/lib/turn-link.ts`)

* `runTurnLink({open, reattach, signal, onEvent, onStatus, wait, isFinalError, lostCode, failedCode})`
  consumes a turn to its terminal event. A stream that closes without `done`/`error` after `meta`
  was seen is a **reconnect**: status `reconnecting` → `GET …/stream?from=<last seq>` with
  exponential backoff (1 s, 2 s, 4 s … capped at 30 s; `domWait` wakes early on `visibilitychange`
  → visible, `online`, or abort) → status `reattached`. The link gives up (`gave_up`) only once
  `TURN_RECONNECT_GIVE_UP_MS` (= claim TTL, 1800 s) has passed since the first disconnect.
  Refusals of the reattach itself are final — which ones is the caller's `isFinalError` (§8.4);
  a close before `meta` throws the caller's `lostCode`, a terminal `error` event without a code
  carries the caller's `failedCode`. The initial `POST` being refused throws as it is.
* `signal` abort (scope change, unmount, selecting another session) ends the **subscription**
  only (`aborted`); the turn keeps running server-side.

## 6. Tests

The shared link: frontend `src/lib/turn-link.test.ts` (12). The chat turn, backend and frontend: §8.5.

## 7. Left for later

* A graceful-shutdown hook that finalizes live turns before the process exits (today the next
  startup sweep does it).
* **Multi-process deployment.** The startup sweep finalizes **every** claim it finds at boot,
  whatever its age — `_claim_is_stale` / `TURN_CLAIM_TTL_S` are deliberately not consulted. This
  is correct for the production deployment, which runs exactly one backend process per ledger: a
  claim can only be held by a live turn of this process, so any claim present at boot is an orphan.
  Running several processes against one ledger would need the sweep gated on
  `_claim_is_stale` (or a per-process owner marker on the claim), otherwise a restarting
  sibling would interrupt a turn that is still live elsewhere.
* Pruning `chat_turn_events` of old completed turns.
* The public `/v1/agents/{id}/invoke-stream` is connection-bound (an API client has no page to
  reattach from).

## 8. The Chat playground's turn

The Chat page's turn (`POST /api/chat/{agent_id}`) is the unit of work §2 describes; what is
specific to chat is listed here.

### 8.1 Shared vs domain code

`services/live_turns.py` holds the domain-neutral half: `LiveTurn` (buffer, `publish`, `subscribe` with the
terminal-event hold-back), `LiveTurnRegistry` (one live turn per key, the pre-`meta` wait of §2),
`EventLogBatcher` (§2 flush policy), `tail_turn` (the ledger path of a reattach, §8.3),
`TurnStreamResponse` / `sse_body` / `parse_from`. `services/chat_turns.py` is the chat domain: the claim on `chat_sessions`, the producer wrapper
around `chat_stream`, the transcript reducer, the sweep.

### 8.2 Lifecycle differences

* **Key and claim.** The live key is `(agent_id, session_id)`. The router fixes the session id before the
  turn starts (`req.session_id`, else `new_session_id()` — the same kind of id `chat_stream` would have
  minted at `meta`), checks `require_turn_capacity` (409 `chat.turn_in_progress {active_turn}` when a turn
  is live here or the session row holds a claim younger than `TURN_CLAIM_TTL_S` = 1800 s) and starts the
  driver. The durable claim — `chat_sessions.active_turn` (= `turns` after `track_session` counted the
  turn), `active_turn_started_at`, `active_turn_token` — is taken **at `meta`**, when the session row
  exists; before that the in-process registry alone refuses a second start. Released after the terminal
  event is durable, before subscribers are handed it.
* **Turn number and sender.** `meta.turn` is the session's turn count; `GET …/turns/{turn}/stream`
  keys on it. `meta.author` is the member who sent **this** turn, in the ledger's
  human-actor convention (`"river"` while the auth gate is off): the base `POST` lets any workspace member
  continue a session while `chat_sessions.actor_id` keeps the first sender (the Memory owner), and
  `ChatMessage` rows carry no author, so the logged `meta` is the durable per-turn ownership record. `/v1`
  streams carry neither (they do not go through the driver).
* **Producer.** The producer is `chat_stream` over `invoke_agent_events`: the policy gate runs there,
  on the driver thread, before any AWS call; a refusal is the first `error` after `meta`, with its
  `policy_decisions` row; the `policy_denied` / `policy_decision` frames flow through the log with their
  `decision_id`. **Terminal `error` data — §4.** The chat turn's `error`
  event carries exactly what §4 describes: the envelope `{code, message, detail}` — an `AppError` as it is
  (the console renders `apiErrors.<code>`), else the sentence `turn_errors.turn_failure` gives the failure, never
  the exception's class and text — and when the Runtime stream ended on the AgentCore SDK's
  terminal error frame (`{"error", "error_type", "message"}`), on a malformed frame (`error_type: MalformedFrame`) or on a structured REJECTED body (`error_type: RuntimeRejected`),
  it is `agent.runtime_error` with `detail: {error_type, transient}`. The console shows the sentence; what the
  frame said is in the backend log. Two more codes the hub itself raises on a turn: `agent.empty_answer` (the
  runtime completed with nothing to show) and `agent.turn_failed` (a failure no other sentence names). A third:
  `agent.runtime_starting` (503) — AgentCore had no environment for the runtime session yet (it ends one after
  about 15 idle minutes) and refused the turn before any answer; for an agent built from a platform template
  the hub has by then sent the same turn again for up to 30 s (`agentcore/runtime.turn_client`,
  `invoke.WAITS_FOR_ITS_RUNTIME`), so the event log and the transcript show ONE turn whatever was sent again —
  the wait happens before the turn's first event after `meta`. The buffered path
  (`invoke_agent_events` → `invoke_agent_text`: imported runtimes and the A2A fallback) and the
  native-stream path answer the same envelope — the one the sync entrances answer (api.md `/v1`).
  Per event the driver runs the transcript reducer **first**, then publishes, then logs — so
  "event in the log ⇒ its rows exist", which is what lets the sweep rebuild only the open bubble. A
  scripted producer that ends without `done`/`error` gets a terminal `error {"message": "interrupted"}`
  appended (`chat_stream` itself always ends on one).
* **Transcript reducer** (`TranscriptRecorder`): `meta` →
  `track_session` + user row; `tool` splits the bubble; `auth_required` after an open bubble is saved after
  its text; `policy_denied` follows its tool row; `truncated`/`complete{truncated}` flags the bubble;
  `error` keeps the partial answer and adds the error row; `done` closes the bubble.
* **Event log** — `chat_turn_events {workspace_id, agent_id, session_id, turn, seq, event, data,
  created_at}`, unique `(agent_id, session_id, turn, seq)`, a workspace-scoped table; chat rows are never
  deleted and key on the session. The stored
  `auth_required` frame drops the single-use authorization `url` (the history row drops it too); the wire
  and the in-memory buffer carry it. **Size:** the log keeps every frame of every console turn, so its
  `delta` rows duplicate the `ChatMessage` text (roughly 2× the transcript, plus one row per tool / policy
  frame); nothing prunes it (§7).
* **Sweep** (`chat_turns.clear_stale_turn_claims`, called at startup in `main.py`): every
  claim found at boot is a dead process's. If the turn's log has no terminal event, the log is replayed
  through the reducer with persistence off, then the open bubble (text after the last `tool`, with its
  truncated flag and deferred asks) and an `error` row `interrupted: the turn stopped before the reply
  finished — what had streamed is kept` are written, and a terminal `error {"message": "interrupted"}`
  event is appended. A claim whose log already ended is only cleared. Never resumed.

### 8.3 Endpoints (additive)

| Method | Path | Notes |
|---|---|---|
| `POST` | `/api/chat/{agent_id}` | Frames carry `id: <seq>`, `meta` carries `turn`. Closing the response does **not** stop the turn. `409 chat.turn_in_progress {active_turn}` before the stream when the session's turn is still running. |
| `GET` | `/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stream?from=<seq>` | Reattach: replays `seq > from` (default 0), tails the live producer (same process) or polls the ledger every `HEARTBEAT_S` while the claim is held, then the terminal event. `404 chat.session_not_found` (another agent / workspace), `404 chat.turn_not_found` (turn ≤ 0 or > `turns`), `409 chat.turn_not_yours {author}` when another member **sent the turn** — ownership is per turn (`chat_turns.turn_author`): the live run's username while the turn runs here, the `author` of its logged `meta` otherwise, the session's actor only for a log whose `meta` carries no `author`; a member who continued a shared session reattaches to their own turn, the session's first owner is refused on it, a viewer who sent neither is refused on both; another member's session is `404 chat.session_not_found` before any turn is looked at. `422 chat.invalid_seq` (`from` not an integer in `0..2^63-1`; `turn` outside it is `422 validation.invalid_request`; `tests/test_turn_param_bounds.py`). A turn with no log and no claim answers a bare `done` (the history has it) — in particular **a turn made through `POST /v1/agents/{id}/invoke`** (sync, no event log): it counts as a session turn, and a reattach to it answers `200` with exactly one frame, `event: done` `{"turn": n}` — no `meta`, no `delta`; the console reads the answer from `…/history`. Route policy: `MEMBER`. |
| `POST` | `/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop` | Stop generating (§8.6). `200 {session_id, turn, stopping}`; the turn ends on its streams with `done {stopped: true}`. Refusals as on the reattach; only the turn's sender. |
| `GET` | `/api/chat/{agent_id}/history?session_id=` | `+ live_turn: {turn, seq, started_at, state: running\|finishing, author} \| null` — the page-load detail; `author` is the turn's sender (same rule), which the page compares with the signed-in member before reattaching. |
| `GET` | `/api/chat/{agent_id}/sessions` | each row `+ live_turn` (same shape). |

### 8.4 Client (`frontend/src/lib/chat-turn.ts`)

`runChatTurnLink` is `runTurnLink` (§5 — same backoff, `domWait` wake-ups, give-up at the claim TTL) with
the chat reattach (`chatApi.reattach`), the chat refusal codes as final (`chat.turn_not_found`,
`chat.turn_not_yours`, `chat.session_not_found`, `chat.invalid_seq`, `agent.not_found`, auth) and
`chat.turn_lost` for a close before `meta`; the session id is read from a getter because a new session's id
is only known from `meta`. Pure helpers of `v2/pages/Chat.tsx`:
`markChatReconnecting` (flags the open bubble; an empty placeholder when none is open yet, removed on
reattach — the link reports `reattached` before it dispatches the replayed events), `giveUpChatMessages`,
`chatReattachPlan(rows, history.live_turn, viewer)` (keeps the rows up to the last `user` row — one turn
runs per session, so the live turn's rows are the trailing ones — and **adds no placeholder**: the replay
from seq 0 builds the rows exactly as a just-sent turn does and the page's busy state is the activity
signal; an empty streaming bubble would never be adopted by the first replayed `delta` and
would stay as an empty row above the answer), and `appendDelta(messages, text, open)` — the one `delta`
reducer (`v2/pages/chat/messages.ts` re-exports it). Copy: `chatPage.turnReconnecting` /
`turnReattached` / `turnInterrupted`. The `error` event with code `policy.denied` renders the
policy-deny card; `policy_denied` frames render their cards. An unmount aborts the subscription only.

### 8.5 Tests

Backend `tests/test_chat_async_turns.py` (16): seq/`meta.turn`/log parity; a subscriber leaving mid-turn
→ rows identical to a watched turn; reattach from a seq (live tail, after completion, ledger poll while
another process holds the claim); refusals; second POST → 409 (a live turn, a foreign fresh claim) and the orphan
takeover past the TTL; the policy gate's refusal + audit row + frame; the policy frames through log and replay;
the `url` never logged; producer failure while nobody watches; a producer ending without a terminal event;
the sweep (finalize from the log, idempotent, only-clear when ended); per-turn ownership on a
shared session (a live turn, a finished one, wire 409 for the first owner on the continuer's turn) and the
session-actor fallback for a log without `author`. Frontend `src/lib/chat-turn.test.ts` (15): + the
page-load replay driven through the pages' reducer steps (`meta, delta, delta, done` → exactly one agent
row; `meta, tool, delta, done` → tool row then one agent row; a reconnect before the first delta), and
`appendDelta`.

### 8.6 Stop generating

A turn does not end when its reader leaves, so "stop" is a request:
`POST /api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop`, by the turn's sender
(the reattach's refusals; a turn that already ended answers `stopping: false`).

* **Two threads, one owner.** The request flips the live turn's switch
  (`services/turn_stop.StopSwitch`, on every `LiveTurn`); the DRIVER thread — the only one
  that ever iterates the producer — sees it at its next event and ends the turn. Nothing
  else touches the producer, so there is no state for two threads to disagree about.
* **The read is ended, not waited for.** The driver is usually blocked reading the runtime's
  response (a platform template sends a keep-alive every 15 s, another runtime may send
  nothing for minutes). `agentcore/runtime.stream_runtime_events` registers its response
  with the switch of the turn its thread drives (`turn_stop.closes`), and the request shuts
  that connection down — `close()` from a second thread would wait for the reader's lock
  until the read timed out. Whatever the producer says next (a delta, a keep-alive, the
  error of the ended read) the turn ends there as stopped; that event is not recorded.
* **Order of the end.** (1) the producer is closed — the runtime's response, the
  session's in-flight slot (`principal_mint.session_turn`), the credential renewals; (2) the
  ending of the runtime environment is ANNOUNCED for the conversation
  (`chat_turns._ENDINGS.begin`); (3) the transcript — what had streamed is saved as the
  `agent` row with `stopped` (an empty marked row when nothing had); (4) the terminal event
  `done {stopped: true}`, logged; (5) the claim is released and the live turn finished — the
  reader has the turn's end here; (6) the entrance's `on_stopped` runs — the Chat route ends
  the runtime session's ENVIRONMENT (`invoke.stop_agent_session`, best effort, failures
  logged redacted): a closed response does not stop an agent, the AgentCore SDK runs an
  entrypoint to its end whoever is reading (bedrock-agentcore 1.17.0), so the
  model would go on, tools would go on being called, and the person's next message would run
  beside the turn they stopped; the announcement is withdrawn when it has returned, whatever
  it said. The session row is NOT stamped `ended_at`: the next turn starts a fresh
  environment under the same id.
* **The next turn waits, not the reader.** Ending an environment takes 6–13 s,
  and the reader has the turn's end before that (step 5). What keeps a next
  turn out of an environment that is being ended is the announcement of step 2, made BEFORE
  anything lets a next turn start
  (steps 4–5): a turn of a conversation that has an ending in flight is accepted at once —
  its `meta`, its row, its claim, its number, so it can be reattached to and stopped — and
  its producer is held right after `meta` (`chat_turns._after_earlier_stops`; `chat_stream`
  sends nothing to the runtime before its `meta` is taken) until no ending is in flight,
  saying `heartbeat` meanwhile. A wait past `STOP_SETTLE_S` (120 s) ends that turn with
  `error` `chat.previous_turn_stopping` and nothing sent — never a turn beside an
  environment that is being ended. The announcements are per conversation and in-process,
  like the registry of live turns (single-process deployment; a process that dies during
  step 6 leaves no announcement and no ended environment).
* **What a stop costs.** The environment's own state goes with it, as after the idle expiry:
  files outside a session-storage mount, a BYOC runtime's in-process state. The conversation
  (ledger transcript, memory, a session manager's stored history) stays.
* **What the agent is told.** The hub sends a runtime one thing per turn, the
  prompt; the conversation's history lives on the runtime's side, which keeps an answer once
  it is finished — so a stopped answer is on the page and in the history and not with the
  agent (asked "did you finish?", it writes the answer again or speaks of an earlier turn).
  The Chat route therefore sends the turn that FOLLOWS a
  stopped one with a note in front of the person's message
  (`services/stopped_turns.carried`, read before the turn writes a row): that the user
  stopped the previous answer, the stopped question (first 2,000 characters), what had
  streamed (its last 12,000 characters — where "go on" continues from) and the tools called
  in that turn, by name, with whether each had returned. It is plain text in the
  conversation's language: never a tool-call record (a call without its result makes a
  model refuse the conversation), never a call's arguments or result. It is built from the
  rows of that one conversation, goes into that conversation's next turn only, and is sent
  once; a conversation whose last turn was not stopped is sent exactly what was typed. The
  transcript keeps the person's own message — the note is not a row and not shown; the
  agent's side (its stored history, a trace, a short-term memory event of that turn) holds
  the prompt as it was sent.
* **What the agent keeps of a stopped answer.** What the person saw, not more. A
  runtime built from the platform's templates records a turn when its answer is FINISHED:
  the session record gains the answer's message, the short-term event is written and a
  message asks for its long-term extraction. Step 6 takes about ten seconds in which the
  environment runs on, so an answer that had less than that left is finished and recorded
  after the stop (an article stopped nine seconds in: the agent then says it finished and
  quotes an ending nobody saw).
  Step 6 is therefore three steps, all before the ending's announcement is withdrawn — so
  before the conversation's next turn reaches the runtime (`services/stopped_record.py`):
  (6a) a mark is written under the conversation's memory prefix,
  `<memory prefix>/<store>/<agent>__<person>/session_<id>/stopping.json`
  `{"cut", "until"}`, for the conversation's own session id and every runtime session
  derived from it; (6b) the environment is ended; (6c) every object version under those
  prefixes written from `cut` on is removed — an object that did not exist is gone, one
  that was overwritten (a mirrored session log, the agent's state file) has its earlier
  content again — and then the mark. `cut` is a whole second: one second before the second
  of the stop, and never earlier than the second after the turn started; what is removed
  beyond the late answer (something written in the stop's own second) is carried by the
  note above. The extraction function (`lambdas/memory_extractor`) reads the mark: an
  event whose time is at or after `cut` is not extracted while the mark is there and has
  not run out (`until`, 15 minutes after the stop: a hub that died leaves a mark behind) —
  its message is redelivered, by which time the event is gone (acknowledged, job
  `SKIPPED` with `skip_code: turn_stopped`) or was kept (extracted as usual); an event
  from before `cut` is extracted at once. Limits: object versions need
  `s3:ListBucketVersions` on a bucket with versioning on (the environment's own bucket has
  both; a workspace role without the action does not) — without them only what is written
  once (a message of the session record, an event) is removed and an overwritten file is
  left as it is (one WARNING line counts them); an environment that could not be ended may
  still write, so its mark is left to run out, as it is when S3 refused a delete — unless
  the prefixes hold nothing but the mark (an agent that keeps no record there), where a
  mark left behind would be the only object of a session the Memory page lists; a record kept anywhere else — a BYOC agent's own store, an
  imported Harness, the environment's memory when it was not ended — is not reached, and
  that agent is told by the note alone. Nothing in 6a–6c raises: the next turn is sent
  whatever happened, with the note, and a WARNING line says what was not done.
* **Not covered.** `/v1`, the console's test invoke and replays have no stop. A turn whose
  claim is held by another process is not stopped from here (single-process deployment).

Tests: `tests/test_chat_stop_generating.py` — the end's order and content, the freed
session, a real loopback connection that went silent (and the `close()` mutant), the
environment hook's place and its failure, refusals, the sender rule; the next turn held
until the ending returned (one held ending, twelve stops in a row with endings of
different lengths, a turn stopped while it waits, a wait past its bound, another
conversation not held, the announcement made before the claim's release).
`tests/test_chat_stopped_turn_carried.py` — the note's content and bounds, the untouched
prompt of a conversation nobody stopped, one conversation and once, a tool call in words.
