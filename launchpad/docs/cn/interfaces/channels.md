# Interface: a chat channel in front of an Agent

- A bot in a chat application (Feishu) answers with ONE Launchpad Agent, **as the person who
  asked**: what an Agent reads for a question is read with that person's own grants, through
  the same principal token and gateway interceptor as a console turn.
- Code: `backend/app/services/channels.py`, `routers/channels.py`,
  `models/ledger.py` (`channels`, `channel_pairings`, `channel_bindings`,
  `channel_binding_events`), the hooks in `services/api_access.py`, `services/users.py`
  (`forget_kept`) and `routers/public_api.py` (`require_caller`); console
  `frontend/src/v2/pages/apiAccess/BindConfirm.tsx`. The channel's process, its host unit
  and the operator's command are described in §8.
- It builds on a person's access credential for `/v1` (`api-access.md`) and changes none of
  its rules. Read that contract first.

## 1. What takes part in a turn

Nothing here stands for "whoever is asking". Three secrets exist, and none of them reads
data alone:

| Held by the channel's process | What it can do | What it cannot do |
|---|---|---|
| The chat application's secret | receive that bot's messages, send as the bot | anything at Launchpad |
| The **channel key** (`lpch_` + 256 random bits; the ledger keeps its SHA-256) | open a binding request for a sender; collect a confirmed one with the number that sender typed | invoke an Agent, name a person, work from anywhere but the host itself (§6) |
| One **access credential** per bound sender (`lpat_`, `api-access.md`) | that person's calls on the channel's Agent | work without the channel key, for another sender, on another Agent, on the console's `/api` |

A sender nobody bound has nothing at the channel's process, and no route lets the process
ask for them.

A channel is registered by an operator for one Agent of one environment and one chat
application (`channels.register`; one active channel per application). It records the
application's id and — set by an operator, once — the organization whose members may write
to the bot. A **sender** is `<application id>:<organization key>:<sender id in that
application>`; the back end refuses a request for a sender of another application or
organization, and a channel without an organization binds nobody.

## 2. A binding is not a program's pairing

A program's pairing (`api-access.md` §3.1) is confirmed without the number of §3 and its
credential reaches every Agent its person sees. So the two are kept apart:

| | A program's pairing | A binding |
|---|---|---|
| Opened by | anybody (`POST /v1/auth/pairings`) | the channel's key, from the host itself (`POST /v1/channel/bindings`) |
| Code | eight letters, `BCDF-GHJK` | ten letters, `BCDFG-HJKLM` |
| Page | `/v2/api-access?view=pair` | `/v2/api-access?view=bind` |
| Console routes | `/api/auth/pairings/{user_code}…` | `/api/auth/channel-bindings/{code}…` |
| What the page shows | the program's own words, labelled as claims | what the console knows: the registered channel, its Agent, its environment, the tail of the sender's id |
| Environment | the person's current one | the channel's; nothing is chosen |
| Collected with | the device code | the device code, the channel key, the sender, the number |

- Neither page finds the other kind's request: each lookup names its origin and its code
  length, and a miss on either counts against the account in the one window
  (`login_guard.pairing_code_misses`).
- A confirmed binding is not handed over by `POST /v1/auth/pairings/token` nor by the
  console's `collect` (`api_access.collect` refuses `origin = channel`).
- **A program may not be called like a channel or its bot** (`channels.name_refusal`; §2.1).
  `POST /v1/auth/pairings` refuses such a `client_name` or `client_host` — it is refused,
  not renamed — and a pairing that was let in is dropped when a channel is registered
  under its name afterwards.
- The program's confirmation page says so in words: it is not a Feishu bot's binding, and
  confirming gives the program every Agent the person sees for seven days.

### 2.1 What a program may call itself

Confirming a program's pairing stays open to every signed-in account — there is no
permission for it — so the two rules above, separate pages and codes and this one, are
what stops a program from passing for the bot. The name rule is therefore held to a list
of names that were tried against it (`backend/tests/channels/test_names.py`).

What a program sent is shown through `api_access.display_text`: word characters and a
little ASCII punctuation; a symbol, a control or a zero-width character is not shown at
all. Of `client_name` and `client_host`:

1. **The letters and digits shown are ASCII or Chinese characters** (compatibility forms
   count as what they fold to). Anything else — Cyrillic or Greek letters that read as
   Latin, an accented letter, the Hangul fillers, which are invisible and which Unicode
   calls letters — is `422 pairing.name_characters`. With these two kinds only, what the
   confirmation page shows is what was compared.
2. **Compared** on a key: NFKC, case folded, everything but letters and digits dropped —
   of everything that was sent, more than is shown — and then the traditional and variant
   forms of the reserved words' characters folded (`飛書機杋噐`, `入`, `亻` and `亽` for
   `人`) and `1`, `l` → `i`, `0` → `o`.
3. **Reserved words**: `飞书`, `feishu`, `机器人`, `bot` anywhere in the key (so `robot`,
   `chatbot`, `Fe1shu`, `Fei Shu`, `机器入`); `lark` as a word of its own — a run of ASCII
   letters and digits, one of its parts by capitals and digits, capitals glued in front of
   a word, letters written apart, or the whole name (`Lark`, `my_lark_box`, `LarkBuild7`,
   `Iark`, `LARKhelper`, `l a r k`, `la rk`; not `clark-mbp`, `skylark`, `Clark`).
4. **A registered channel's name**: the key contains it, or is more than half of it
   (`数据助手Pro` and `数据助` against `数据助手`; not `数据`). A channel's name therefore has
   at least four letters or digits, or two with a Chinese character
   (`422 channel.name_too_short` at registration).

Items 3 and 4 are `422 pairing.name_reserved`. Either answer carries
`detail: {field: "client_name" | "client_host", why: "characters" | "word" | "channel"}`
with the `word` or the `characters` (code points); it never repeats a channel's name — a
pairing is asked for by anybody. A machine's name is not always a person's to change
(`robotics-lab-3` holds `bot`): a program refused for `client_host` pairs without it, as
the sample client does.

**Asked again**, because a channel can be registered after a program's pairing was opened
(`channels.named_like_a_channel_since`): where a person looks the pairing up — show,
confirm and decline answer `404 pairing.not_found` and the pairing is dropped — and where
its credential would be handed over (`410 pairing.denied`, confirmed or not). No
credential named like a registered channel is issued to a program.

**Not eliminated.** Look-alike and traditional characters of a CHANNEL's own name
(`数据肋手`, `數據助手` against `数据助手`): there is no general table of them, and the
folding above covers the reserved words only — and of those, the look-alikes that were
found, not every character that resembles one. `lark` glued to other lowercase letters
(`larkdata`, `mylark`): nothing but a dictionary tells them from `skylark`. A reserved word
with one letter changed (`feishv`). A name that merely shares a word with the
channel's (`智能助手`). A credential a program was given before a channel took its name
keeps that name in its owner's list, where it is listed as a program's. The first rule —
another page, another code shape, and the sentence on the program's page — does not
depend on any of this.

## 3. Binding

```
sender (direct chat) ─▶ bot ─ POST /v1/channel/bindings {sender} ─▶ code BCDFG-HJKLM (10 min)
        ◀── "open the console's binding page, enter BCDFG-HJKLM; your id ends …st0001"
person, signed in: GET  /api/auth/channel-bindings/{code}     what the console knows
                   POST /api/auth/channel-bindings/{code}/approve ─▶ password at the provider
                   back at /v2/api-access?view=bind&confirmed=1&code=…
                   GET  /api/auth/channel-bindings/{code}/number   six digits, no-store
sender ─ the six digits ─▶ bot ─ POST /v1/channel/bindings/token {device_code, number}
                                 + X-Launchpad-Channel-Subject: <the sender of THAT message>
        ◀── 200 {access_token, username, agent_id, replaced[]}   once
```

1. **The request.** One per sender: a new one replaces what was waiting. The answer names
   the binding page (no code in the address) and the tail of the sender's id; the bot's
   message repeats that tail and the page shows it, so the person has something to compare.
   The row is an `api_pairings` row with `origin = channel` plus a `channel_pairings` row
   (channel, sender, the number, wrong numbers so far).
2. **The confirmation** is the access credential's own (`api-access.md` §3): a `POST`, the
   provider with `prompt=login` and `max_age=0`, the answer for the asking account carrying
   a new authentication made for this request. The approve route takes no body: the
   environment is the channel's, and an account without a grant to it is refused
   (`403 channel.no_environment_grant`) — by the page's first read already, which then
   names neither the Agent nor the environment. At the provider's answer the channel must still be
   active and the environment still the channel's.
3. **The number.** A confirmation proves who confirmed in the console. It does not prove
   that this person is the sender the request was opened for — a code can be forwarded. So
   the confirming account, after the password, is shown six digits
   (`GET …/number`: that account only, `404` for anybody else and before the confirmation;
   `Cache-Control: no-store`; made once by a conditional write, so two pages opened together
   read the same number) and sends them back in the chat.
4. **Collecting** (`channels.collect`) judges everything on ONE reading of the request,
   under the lock every account change takes, and hands over in one commit:
   - the request must be this channel's, and the header must name the sender it was opened
     for (`403 channel.sender_mismatch` otherwise — the number counts only from that sender;
     compared as bytes, so a sender that is not ASCII is simply another sender);
   - not confirmed: `202 {status: "pending"}`; confirmed but no number shown yet, or none
     handed in: `202 {status: "awaiting_number"}` — nothing handed in before a number exists
     is a miss, and nothing is "the number";
   - a number handed in takes one of the request's five tries BEFORE it is looked at — a
     conditional update, so numbers handed in together take their tries one after another
     whatever else serializes them (the lock is one process's; the update is the ledger's),
     and five are compared, never more. A wrong one: `403 channel.number_wrong {tries}`;
     the fifth spends the request (`410 pairing.denied`);
   - what is not six ASCII digits — full-width digits, another script's, a stray space — is
     `422 channel.number_malformed`, said before the request is read, and takes no try: it
     cannot be the number, so refusing it gives a guesser nothing, and it is the channel
     process's mistake rather than one of the person's five tries. (The process folds
     full-width digits before it hands a number in.)
   - the account's limit of credentials (`api_access_max_per_user`) does not count the
     account's own bindings on this channel that this one ends: binding again at the limit
     replaces, it does not add. A sender's binding with ANOTHER account frees nothing;
   - the right number: the request is spent, the credential issued (`origin = channel`), its
     `channel_bindings` row and the `bound` record written, and what the sender and the
     account held on this channel before is ended — in that one transaction.
5. **What the answer says.** `username`: whose credential it is — the bot tells the sender,
   which is the only sign that somebody else confirmed the sender's request. `replaced`: the
   senders whose binding of the same account this one ended (§5).

Refusals of the pages come back as `/v2/api-access?view=bind&code=…&error=<code>`; besides
the access credential's own: `channel.binding_not_found`, `channel.no_environment_grant`.

## 4. A turn

The ordinary `/v1` call (`GET /v1/me`, `GET /v1/agents`, `POST /v1/agents/{id}/invoke[-stream]`,
`POST /v1/auth/logout`) with three headers: `Authorization: Bearer lpat_…`,
`X-Launchpad-Channel: lpch_…`, `X-Launchpad-Channel-Subject: <sender>`. After
`api_access.resolve` — every existing check of the credential, unchanged and first —
`channels.admit` decides, in the one place `/v1` reads a credential:

| The request carries | Answer |
|---|---|
| a program's credential, no channel key | an ordinary `/v1` call |
| a program's credential and a channel key | `401 auth.invalid_token` |
| a channel credential without the key, with another channel's key, with a key not sent from the host itself, or whose `channel_bindings` row is gone | `401 auth.invalid_token` |
| a channel credential, its key, no sender or another sender | `403 channel.sender_mismatch` (the channel process's own mistake; a WARNING) |
| a channel credential, its key, its sender | the person's call — on the channel's Agent only: any other Agent is `404 agent.not_found`, the list holds that one Agent |

"Only for that sender" is not a line of defence of its own: the sender is what the
channel's process reports. It stands against the process using one person's credential
for another person's message.

Everything downstream is the one invoke chain: the principal is the user, the conversation
is the person's (`chat_sessions.source = feishu`, decided by what the credential was
confirmed for, never by the request), the hub signs the principal token and seals the
person's 15-minute token in it, and the gateway's interceptor writes it onto the call.
`coa/caller-ref.entry` is `feishu` — a label for COA's audit line, used for nothing else.

## 5. One account, one sender; what ends a binding; the record

- **One sender holds one binding of a channel, and one account is bound to one sender of a
  channel** (two unique constraints on `channel_bindings`). Collecting ends, in the same
  transaction, the binding this sender held and every binding of the same account on the
  channel; `replaced` names the senders that lost theirs and the channel's process tells
  them, so that an account bound to somebody else's sender does not go unnoticed by the
  person who was using it.
- **Everything that ends an access credential ends the binding**, because a binding is a
  credential: seven days, three idle days, sign-out, the provider's notice, a disabled,
  expired or deleted account, a withdrawn environment grant, the owner's or an
  administrator's revocation, the provider refusing its kept sign-in (`api-access.md` §2).
  `users.forget_kept` — the one place a credential row is deleted — removes the
  `channel_bindings` row with it and writes the `ended` record with the reason.
- **Unbinding in the chat** is `POST /v1/auth/logout` with the three headers; the record
  keeps it apart (`unbound_in_chat`) from a credential its owner revoked in the console.
- **Taking a channel off** (`channels.end`): the key stops working, every credential
  confirmed for it is deleted through `forget_kept` (so its kept sign-in is revoked at the
  provider by the usual rule), and what was waiting to be confirmed is gone.
- **The record** (`channel_binding_events`) is append-only: one `bound` row and one `ended`
  row per binding, with the channel, the WHOLE sender id, the account, the credential id,
  the time and, for `ended`, why — `expired`, `idle`, `signed_out`, `provider_logout`,
  `account_disabled`, `disabled_at_provider`, `account_expired`, `account_deleted`,
  `no_workspace_grant`, `revoked_by_owner`, `unbound_in_chat`, `revoked_by_administrator`,
  `provider_refused`, `rebound_by_sender`, `account_bound_elsewhere`, `channel_ended`, and
  the access credential's other reasons. A binding found without its credential when the
  account or the sender binds again — the two go together everywhere, so something went
  wrong elsewhere — is ended with a record like any other. No code updates or deletes a
  row, and the ledger itself refuses to: three triggers on the table
  (`core/db.CHANNEL_RECORD_TRIGGERS`, made with every start) abort an update, a delete and
  an insert that would replace a row (`REPLACE INTO`), whoever asks. It is not an environment's table and outlives the credential, the channel
  and the account. Pages and log lines show
  the last six characters of a sender id; the whole id is here.

## 6. Where the channel key counts

The channel's process runs on the console host and connects to the back end's loopback
port. `channels.is_local` honours a channel key only on a request whose transport peer is
loopback and which carries no `X-Forwarded-For`, `X-Real-IP` or `Forwarded` header — the
public entrance always adds one. The entrance, for its part, answers `404` under
`/v1/channel/` and clears the two channel headers on everything it forwards (§8). A key
or a copy of the process's store taken elsewhere opens, collects and invokes nothing.

## 7. Threat model

| Threat | What stands against it |
|---|---|
| A binding code is forwarded, read out, posted in a group | the confirmer is shown the number; it counts only from the sender the request was opened for, in that sender's own chat |
| Somebody guesses the number | five tries per confirmation, each confirmation a password; a try is taken, atomically, before a number is compared |
| A program poses as the bot | another page, another code shape; the program's page says what confirming gives away; reserved names, asked again at the lookup and at the handover (§2.1 — with what that rule does not cover) |
| An account is talked into confirming and handing the number to somebody else | **not eliminated** (weakest point 1). The page names the sender's tail and the consequence; the person who was using the account on the bot is told; the record keeps the whole sender id |
| The same account bound to two senders at once | one account, one sender per channel |
| The channel's process is taken over | it holds the bound senders' credentials for one Agent, until an operator ends the channel; it cannot ask for anybody who did not bind, reach another Agent or the console. It also sends as the real bot (weakest point 2). The host's instance role and the ledger are out of its reach (§8) |
| The channel key or the process's store is copied off the host | honoured from the host itself only |
| The chat application's secret leaks | its holder receives a share of the bot's messages (the platform delivers each to one connection) and sends as the bot; no call at Launchpad. Reset it at the platform |
| A credential outlives the person's standing | every use re-reads the account (`api_access.resolve`) before the channel's rules |
| A turn in flight when the binding ends | the turn's data calls stop with the kept sign-in; the channel's process asks `GET /v1/me` again before it sends the answer and does not send it when the binding is over |
| Nobody can tell afterwards who was bound | the append-only record |

**Weakest points**

1. A person who believes the story confirms a binding for somebody else's sender *and*
   sends that person the number. What limits it: seven days, the notice to the sender the
   account was bound to, the list on the API access page, the record. Closing it needs the
   chat platform to prove that the confirmer is the sender (its own sign-in on the binding
   page); not done.
2. Whoever controls the channel's process or the application's secret can write to people
   as the real bot ("bind again, the code is …") and the binding page will show the real
   channel. Ending the channel and resetting the application's secret are the answer; the
   operator's steps are in the deployment guide.
3. What an Agent answered is a message of the chat platform from then on: stored there,
   on every device of the person, in previews and searches.

## 8. The channel's process and the host

Not part of the back end: a separate process with its own system user and dependencies,
which holds the long connection to the chat platform and calls `/v1` on loopback. Its
unit, how it is kept from the instance role and the ledger, the entrance's rules for
`/v1/channel/` and the operator's command (register, set the organization, end, list,
read the record) are in `deploy.md` §16. The process itself: `channels/feishu`
(`feishu_channel/channel.py` is what it does with a message).

## 9. Tests

- `backend/tests/channels/test_binding.py` — the walk; the two kinds of request kept apart;
  the number (before it is shown, who reads it, never cached, one per request, the sender
  it counts from, five tries, twenty-four at once on SQLite with the lock and without it,
  a try taken before the comparison, what is not six ASCII digits, a sender that is not
  ASCII); the environment; senders of another application or organization; one account,
  one sender.
- `test_names.py` — what a program may call itself: the list of names and machine
  names, what is not shown, the refusal's detail, a channel registered after the pairing
  was opened (before and after its confirmation), a channel's own name.
- `test_turn.py` — the turn as the person through the interceptor; each limit of a channel
  credential with a second channel; the key alone; the key from elsewhere; a credential
  whose binding row is gone.
- `test_endings.py` — every ending of an access credential on a channel credential, with
  its reason in the record; ending a channel (the ledger and the provider); the record
  outliving the credential, the account and the channel; the ledger refusing an update, a
  delete or a replacing insert of a row, nine ways.
- `frontend/src/v2/pages/ApiAccess.test.tsx` — the binding page and what the program's page
  says.
- `backend/tests/channels/test_operator_command.py` — the operator's ledger command.
- `channels/feishu/tests/` — the process: which events count, binding, the turn, the answer
  that is not sent when the binding ended meanwhile (`test_channel.py`); where it may
  connect, what it is given and keeps (`test_process.py`); the process with the platform's
  own SDK against a stand-in platform, and what its log holds (`test_sdk.py`).
- `tests/e2e/oidc-local/feishu_bot.py` — the process (the platform's own SDK) against a
  stand-in for the platform, the real Keycloak, this back end behind the product's nginx
  site, and COA's service behind the interceptor: 47 checks, each removed check of §3–§6
  fails one of them.
- `infra/tests/test_feishu_channel_unit.py`, `test_feishu_channel_command.py`,
  `test_nginx_site.py` — the unit's restrictions line by line, the operator's command on a
  stand-in host, the entrance's two rules.

## 10. Not done

- No permission that keeps an account from confirming a program's pairing: decided
  against for now; §2.1 is what stands instead.
- A signed-in account that has a binding code can decline the request, as with a program's
  pairing: whoever was shown a code may say no to it.

- No proof by the chat platform that the confirmer is the sender (weakest point 1).
- Direct chats only; no group, no card, no file.
- No console page for channels: an operator registers and ends them on the host.
- No end of a binding when the person leaves the chat platform's organization; the
  Launchpad account is what an administrator disables.
