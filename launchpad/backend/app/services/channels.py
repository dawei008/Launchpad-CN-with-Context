"""A chat channel in front of an Agent: a bot in a chat application (Feishu) answers with
one Launchpad Agent, as the person who asked.

Contract: ``docs/cn/interfaces/channels.md``.

**No credential here stands for "whoever is asking".** Two secrets take part in a turn and
neither is enough alone:

* the **channel key** (``lpch_`` + 256 random bits; the ledger keeps its SHA-256). An
  administrator registers a channel for ONE Agent of one environment and the channel's
  process gets the key. With it the process opens a binding request for a sender of the
  chat application and collects a confirmed one. It names no person and invokes nothing,
  and it is honoured only on a request that reached the back end over loopback, from the
  host itself (``is_local``).
* a person's own **access credential** (``services/api_access.py``, ``lpat_``): confirmed
  by that person in the console, with the password entered at the identity provider at
  that moment — the existing confirmation, unchanged. A credential confirmed for a channel
  (``origin = channel``, a ``channel_bindings`` row) is narrower than a program's: it
  works only together with that channel's key, only for the sender it was confirmed for,
  and only on that channel's Agent.

So every turn traces back to one confirmation a person made, and everything that ends an
access credential ends the binding with it (``credentials_ended``, called from the one
place a credential row is deleted).

**A binding is not a program's pairing.** It has its own page, its own routes and its own
code — ten letters where a program's user code has eight — and neither page finds the
other's request. A program's pairing may not be called like a channel (``name_refusal``):
it is confirmed without the number below and its credential reaches every Agent its
person sees, so it must not be able to pass for the bot. Its name and machine name hold
ASCII and Chinese characters only — what the page shows is what was compared — and the
name is asked again when a person looks the pairing up and when its credential would be
handed over (``named_like_a_channel_since``): a channel may be registered in between.

**Who is on the other side of the chat.** The confirmation proves who confirmed in the
console; by itself it does not prove that this person is the sender the request was opened
for (a forwarded code). So a binding is collected only with the **number**: six digits the
confirming account is shown AFTER the password (``number_for``), which they send back in
the chat. The channel's process hands in what the sender it opened the request for typed
— and says which sender typed it. Each number handed in takes one of the request's
``ECHO_MISS_LIMIT`` tries before it is looked at (``_take_try``, a conditional write):
five are compared, however many arrive together, and the last wrong one spends the
request.

**One account, one sender.** Collecting ends, in the same transaction, the binding this
sender held and every binding of the same account on the same channel; the answer names
the senders that lost theirs, and the channel's process tells them.

**What stays.** ``channel_binding_events`` is append-only: who was bound to which sender,
when, and when and why it ended. It outlives the credential, the channel and the account.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.config import Settings, get_settings
from app.core.errors import AppError, NotFoundError
from app.models.ledger import (
    Agent,
    ApiCredential,
    ApiPairing,
    Channel,
    ChannelBinding,
    ChannelBindingEvent,
    ChannelPairing,
    User,
    Workspace,
)
from app.services import api_access, login_guard
from app.services import users as users_service

logger = logging.getLogger("launchpad.channels")

KEY_PREFIX = "lpch_"
KIND_FEISHU = "feishu"
KINDS = (KIND_FEISHU,)
STATUS_ACTIVE = "active"
STATUS_ENDED = "ended"

# A binding code: the alphabet of a program's user code, TEN letters (shown 5-5). A
# program's user code has eight (4-4): a code of one kind is not even well-formed on the
# other kind's page.
BIND_CODE_LENGTH = 10
ECHO_DIGITS = 6
ECHO_MISS_LIMIT = 5
# a channel's name is refused in every program's name: not two or three letters
MIN_NAME_KEY = 4          # letters and digits
MIN_NAME_KEY_CHINESE = 2  # … when the name has a Chinese character
_MAX_SUBJECT = 200

# What a program's pairing may not call itself (compared on `name_key`): the words by
# which people know the bot — anywhere in the name, or, for a word that is also part of
# ordinary names (clark, skylark), as a word of its own — and every registered channel's
# own name. `robot`, `chatbot` are in `bot`.
RESERVED_WORDS = ("飞书", "feishu", "机器人", "bot")
RESERVED_WHOLE_WORDS = ("lark",)
# Folded before the comparison, on both sides: the traditional and variant forms of the
# reserved words' characters and the ASCII look-alikes of i and o. A name's letters are
# ASCII or Chinese characters to begin with (`unusual_characters`), so this short table and
# NFKC are all the folding there is to do.
_FOLD = str.maketrans({"飛": "飞", "書": "书", "機": "机", "杋": "机", "噐": "器", "入": "人",
                       "亻": "人", "亽": "人", "1": "i", "l": "i", "0": "o"})
_WORD_PART = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_CAPITALS_BEFORE_A_WORD = re.compile(r"[A-Z]{2,}(?=[a-z])")    # LARKhelper → LARK
_NUMBER = re.compile(r"[0-9]{6}", re.ASCII)

EVENT_BOUND = "bound"
EVENT_ENDED = "ended"
WHY_REPLACED_BY_SENDER = "rebound_by_sender"      # the same sender confirmed again
WHY_REPLACED_BY_ACCOUNT = "account_bound_elsewhere"  # the account was bound to another sender
WHY_CHANNEL_ENDED = "channel_ended"
WHY_UNBOUND = "unbound_in_chat"                  # the sender said so to the bot
WHY_UNKNOWN = "ended"

CODE_KEY_INVALID = "channel.invalid_key"
CODE_ECHO_WRONG = "channel.number_wrong"
CODE_ECHO_MALFORMED = "channel.number_malformed"
CODE_SUBJECT_MISMATCH = "channel.sender_mismatch"
CODE_SENDER_INVALID = "channel.invalid_sender"
CODE_NOT_FOUND = "channel.not_found"
CODE_NAME_RESERVED = "pairing.name_reserved"
CODE_NAME_CHARACTERS = "pairing.name_characters"
CODE_BINDING_NOT_FOUND = "channel.binding_not_found"
CODE_ENVIRONMENT = "channel.no_environment_grant"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


# ── names and senders ────────────────────────────────────────────────────────────────


def _chinese(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def unusual_characters(shown: str | None) -> list[str]:
    """The letters and digits of a name AS IT IS SHOWN (``api_access.display_text``: word
    characters and a little ASCII punctuation — everything else a program sent is not
    shown at all) that are neither ASCII nor Chinese characters, compatibility forms
    folded first. A name with one is refused: another script's letters pass for Latin
    ones and some "letters" are invisible (the Hangul fillers), so only with these two
    kinds is what the confirmation page shows what was compared."""
    found: list[str] = []
    for ch in shown or "":
        if ch.isalnum() and ch not in found and any(
                part.isalnum() and not (part.isascii() or _chinese(part))
                for part in unicodedata.normalize("NFKC", ch)):
            found.append(ch)
    return found


def name_key(text: str | None) -> str:
    """A name as it is compared: compatibility forms folded, case folded, everything that
    is not a letter or a digit dropped, look-alikes folded (``_FOLD``)."""
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    return "".join(ch for ch in folded if ch.isalnum()).translate(_FOLD)


def _words(text: str | None) -> set[str]:
    """The ASCII words of a name, as keys: every run of letters and digits; its parts by
    capitals and digits (``LarkBuild7`` → ``lark``, ``build``, ``7``); capitals glued in
    front of a word (``LARKhelper`` → ``lark``); letters written apart, read together
    (``l a r k``, ``L-A-R-K``); and the name as a whole (``la rk``)."""
    folded = unicodedata.normalize("NFKC", text or "")
    found: set[str] = {name_key(folded)}
    apart: list[str] = []
    for run in [*re.findall(r"[A-Za-z0-9]+", folded), ""]:
        if len(run) == 1:
            apart.append(run)
            continue
        if len(apart) > 1:
            found.add(name_key("".join(apart)))
        apart = []
        found.add(name_key(run))
        found.update(name_key(part) for part in _WORD_PART.findall(run))
        found.update(name_key(part) for part in _CAPITALS_BEFORE_A_WORD.findall(run))
    found.discard("")
    return found


@dataclass(frozen=True)
class NameRefusal:
    """Why a program may not be called what it said: ``field`` is the request's field,
    ``why`` one of ``characters`` | ``word`` | ``channel``."""

    field: str
    why: str
    word: str | None = None
    characters: tuple[str, ...] = ()

    def error(self) -> AppError:
        what = "machine name" if self.field == "client_host" else "name"
        if self.why == "characters":
            codes = [f"U+{ord(ch):04X}" for ch in self.characters[:5]]
            return AppError(
                CODE_NAME_CHARACTERS,
                f"The letters and digits of the program's {what} may be ASCII or Chinese "
                f"characters only (found {', '.join(codes)})",
                {"field": self.field, "why": self.why, "characters": codes}, status_code=422)
        if self.why == "word":
            return AppError(
                CODE_NAME_RESERVED,
                f"The program's {what} holds {self.word!r}, a word a chat bot is known by — "
                "a program may not be called like one; choose another"
                + (" or leave the machine name out" if self.field == "client_host" else ""),
                {"field": self.field, "why": self.why, "word": self.word}, status_code=422)
        # a pairing is asked for by anybody: the answer does not say the channel's name
        return AppError(
            CODE_NAME_RESERVED,
            f"The program's {what} is like a chat channel's name — a program may not be "
            "called like one; choose another",
            {"field": self.field, "why": self.why}, status_code=422)


def name_refusal(db: Session, *, client_name: str | None,
                 client_host: str | None) -> NameRefusal | None:
    """Whether a program's pairing would read like the bot on the page where a person
    confirms it — what it calls itself, or the machine it says it runs on:

    * a letter or digit, among what is shown of it, that is neither ASCII nor a Chinese
      character (``unusual_characters``);
    * a reserved word in it (``RESERVED_WORDS`` anywhere, ``RESERVED_WHOLE_WORDS`` as a
      word of its own);
    * a registered channel's name in it, or it being most of a channel's name.

    Look-alike and traditional characters of a CHANNEL's name are not folded — there is
    no general table of them (`channels.md` §3.1)."""
    channel_names = [key for key in (
        name_key(name) for name in db.scalars(select(Channel.name)).all()) if key]
    for field, text, limit in (("client_name", client_name, 64), ("client_host", client_host, 128)):
        odd = unusual_characters(api_access.display_text(text, limit))
        if odd:
            return NameRefusal(field, "characters", characters=tuple(odd))
        # compared on everything the program sent: more than is shown, never less
        key = name_key(text)
        if not key:
            continue
        for word in RESERVED_WORDS:
            if name_key(word) in key:
                return NameRefusal(field, "word", word=word)
        words = _words(text)
        for word in RESERVED_WHOLE_WORDS:
            if name_key(word) in words:
                return NameRefusal(field, "word", word=word)
        for other in channel_names:
            if other in key or (key in other and 2 * len(key) > len(other)):
                return NameRefusal(field, "channel")
    return None


def refuse_reserved_name(db: Session, *, client_name: str | None,
                         client_host: str | None) -> None:
    refusal = name_refusal(db, client_name=client_name, client_host=client_host)
    if refusal is not None:
        raise refusal.error()


def named_like_a_channel_since(db: Session, pairing: ApiPairing) -> bool:
    """Whether a program's pairing that was let in is, by now, called like a channel: one
    registered after the pairing was opened. Asked where a person looks the pairing up and
    where its credential would be handed over; such a pairing is dropped."""
    if pairing.origin != api_access.ORIGIN_PAIRING:
        return False
    return name_refusal(db, client_name=pairing.client_name,
                        client_host=pairing.client_host) is not None


def _part(value: str | None) -> str | None:
    text = (value or "").strip()
    if not text or not text.isascii() or not text.isprintable() or " " in text or ":" in text:
        return None
    return text


def subject_of(app_id: str | None, tenant: str | None, sender: str | None) -> str | None:
    """``<app>:<organization>:<sender id>`` — one sender of ONE chat application in one
    organization. Printable ASCII without spaces or colons, bounded; else no subject."""
    parts = [_part(app_id), _part(tenant), _part(sender)]
    if not all(parts):
        return None
    subject = ":".join(str(part) for part in parts)
    return subject if len(subject) <= _MAX_SUBJECT else None


def subject_in(channel: Channel, subject: str | None) -> bool:
    """Whether ``subject`` is a well-formed sender of THIS channel's application and
    organization. A channel without an organization has no senders."""
    if not subject or not channel.tenant_key:
        return False
    parts = subject.split(":")
    return (len(parts) == 3 and subject_of(*parts) == subject
            and parts[0] == channel.app_id and parts[1] == channel.tenant_key)


def display_subject(subject: str) -> str:
    """What a page or a log line shows of a sender: the last six characters of the id.
    The whole id is in ``channel_binding_events``."""
    return "…" + subject.rsplit(":", 1)[-1][-6:]


def normalize_bind_code(value: str | None) -> str | None:
    text = "".join(ch for ch in (value or "").upper() if ch.isalnum())
    if len(text) != BIND_CODE_LENGTH or any(
            ch not in api_access.USER_CODE_ALPHABET for ch in text):
        return None
    return text


def format_bind_code(code: str) -> str:
    return f"{code[:5]}-{code[5:]}"


def is_local(request: Request) -> bool:
    """Whether the request reached the back end from the host itself, over loopback and
    not through the public entrance. The entrance (nginx) always adds ``X-Forwarded-For``;
    the channel's process connects to the back end's loopback port directly."""
    headers = request.headers
    if any(name in headers for name in ("x-forwarded-for", "x-real-ip", "forwarded")):
        return False
    try:
        return ipaddress.ip_address(login_guard.peer_address(request)).is_loopback
    except ValueError:
        return False


# ── the record that stays ────────────────────────────────────────────────────────────


def _record(db: Session, event: str, channel: Channel | None, *, channel_id: str,
            subject: str, user_id: str, username: str, credential_id: str,
            reason: str | None = None) -> None:
    db.add(ChannelBindingEvent(
        at=api_access.clock.now(), event=event, why=reason, channel_id=channel_id,
        channel_kind=channel.kind if channel else "", channel_name=channel.name if channel else "",
        environment=channel.workspace_id if channel else "",
        agent_id=channel.agent_id if channel else "", subject=subject, user_id=user_id,
        username=username, credential_id=credential_id))


def credentials_ended(db: Session, rows: Sequence[ApiCredential],
                      why: str | Mapping[str, str] | None = None) -> None:
    """Access credentials are being deleted (``users.forget_kept``, the one place): the
    bindings among them go with them and each leaves its ``ended`` record. Staged."""
    ids = [row.id for row in rows]
    if not ids:
        return
    bound = db.scalars(select(ChannelBinding).where(ChannelBinding.credential_id.in_(ids))).all()
    for binding in bound:
        reason = why.get(binding.credential_id) if isinstance(why, Mapping) else why
        user = db.get(User, binding.user_id)
        _record(db, EVENT_ENDED, db.get(Channel, binding.channel_id),
                channel_id=binding.channel_id, subject=binding.subject,
                user_id=binding.user_id, username=user.username if user else "",
                credential_id=binding.credential_id, reason=reason or WHY_UNKNOWN)
        db.delete(binding)
    if bound:
        db.flush()


def history(db: Session, *, account: str | None = None, sender: str | None = None,
            channel_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """The binding record, newest first: for an account (user name or id), a sender (the
    whole id or its tail) and / or a channel."""
    query = select(ChannelBindingEvent).order_by(ChannelBindingEvent.id.desc())
    if channel_id:
        query = query.where(ChannelBindingEvent.channel_id == channel_id)
    if account:
        query = query.where((ChannelBindingEvent.username == account)
                            | (ChannelBindingEvent.user_id == account))
    if sender:
        query = query.where(ChannelBindingEvent.subject.endswith(sender))
    return [{"at": users_service.as_utc(row.at).isoformat(), "event": row.event,
             "reason": row.why, "channel_id": row.channel_id, "channel": row.channel_name,
             "environment": row.environment, "agent_id": row.agent_id, "sender": row.subject,
             "user_id": row.user_id, "username": row.username,
             "credential_id": row.credential_id}
            for row in db.scalars(query.limit(max(1, min(limit, 2000)))).all()]


# ── an administrator's part ──────────────────────────────────────────────────────────


def register(db: Session, *, kind: str, workspace_id: str, agent_id: str, name: str,
             app_id: str, tenant_key: str | None = None,
             created_by: str | None = None) -> tuple[Channel, str]:
    """A new channel for ``agent_id``; returns the row and the channel key — the only time
    the key exists outside the caller's memory."""
    if kind not in KINDS:
        raise AppError("channel.unknown_kind", f"unknown channel kind {kind!r}", status_code=422)
    if db.get(Workspace, workspace_id) is None:
        raise NotFoundError("workspace.not_found", "environment not found")
    agent = db.get(Agent, agent_id)
    if agent is None or (agent.workspace_id or workspace_id) != workspace_id:
        raise NotFoundError("agent.not_found", "agent not found")
    shown = api_access.display_text(name, 64)
    if not shown or not name_key(shown):
        raise AppError("channel.name_required", "a channel needs a name", status_code=422)
    least = MIN_NAME_KEY_CHINESE if any(_chinese(ch) for ch in shown) else MIN_NAME_KEY
    if len(name_key(shown)) < least:
        # every program's name that holds the channel's is refused: a name of two or
        # three letters would refuse a great many
        raise AppError("channel.name_too_short",
                       f"a channel's name has at least {MIN_NAME_KEY} letters or digits, "
                       f"or {MIN_NAME_KEY_CHINESE} with a Chinese character", status_code=422)
    if _part(app_id) is None or (tenant_key is not None and _part(tenant_key) is None):
        raise AppError(CODE_SENDER_INVALID, "the application id / organization key is not usable",
                       status_code=422)
    taken = db.scalars(select(Channel).where(
        Channel.app_id == app_id, Channel.status == STATUS_ACTIVE)).first()
    if taken is not None:
        raise AppError("channel.app_in_use",
                       "this chat application already has an active channel", status_code=409)
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    row = Channel(kind=kind, workspace_id=workspace_id, agent_id=agent_id, name=shown,
                  app_id=app_id, tenant_key=tenant_key, key_hash=_hash(raw),
                  status=STATUS_ACTIVE, created_by=created_by)
    db.add(row)
    db.commit()
    logger.info("channel %s (%s) registered for agent %s", row.id, kind, agent_id)
    return row, raw


def set_tenant(db: Session, channel_id: str, tenant_key: str) -> Channel:
    """An operator says which organization's members may write to the channel's bot. Only
    while the channel has none: another organization is another channel."""
    row = db.get(Channel, channel_id)
    if row is None or row.status != STATUS_ACTIVE:
        raise NotFoundError(CODE_NOT_FOUND, "channel not found")
    if _part(tenant_key) is None:
        raise AppError(CODE_SENDER_INVALID, "the organization key is not usable", status_code=422)
    if row.tenant_key and row.tenant_key != tenant_key:
        raise AppError("channel.tenant_set",
                       "this channel already has an organization — register another channel",
                       status_code=409)
    row.tenant_key = tenant_key
    db.commit()
    return row


def end(db: Session, channel_id: str) -> int:
    """An administrator takes a channel off: its key stops working, every access
    credential confirmed for it ends (and its kept sign-in is revoked at the provider)
    and what was waiting to be confirmed is gone. Returns how many credentials ended."""
    with users_service.account_mutation_lock():
        db.expire_all()
        row = db.get(Channel, channel_id)
        if row is None:
            raise NotFoundError(CODE_NOT_FOUND, "channel not found")
        row.status = STATUS_ENDED
        ids = db.scalars(select(ChannelBinding.credential_id).where(
            ChannelBinding.channel_id == row.id)).all()
        credentials = db.scalars(
            select(ApiCredential).where(ApiCredential.id.in_(ids))).all() if ids else []
        users_service.forget_kept(db, credentials=credentials, why=WHY_CHANNEL_ENDED)
        _drop_requests(db, ChannelPairing.channel_id == row.id)
        db.commit()
    logger.info("channel %s ended: %d credentials", channel_id, len(credentials))
    return len(credentials)


def keeps_sign_ins(db: Session, channel_id: str) -> bool:
    """Whether a binding of the channel keeps a sign-in of its own (a refresh token that
    ending the channel must have revoked at the identity provider)."""
    ids = db.scalars(select(ChannelBinding.credential_id).where(
        ChannelBinding.channel_id == channel_id)).all()
    return bool(ids) and db.scalars(select(ApiCredential.id).where(
        ApiCredential.id.in_(ids), ApiCredential.refresh_token.is_not(None))).first() is not None


def list_channels(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(select(Channel).order_by(Channel.created_at)).all()
    bound = {row.id: len(db.scalars(select(ChannelBinding.credential_id).where(
        ChannelBinding.channel_id == row.id)).all()) for row in rows}
    return [{"id": row.id, "kind": row.kind, "name": row.name, "status": row.status,
             "workspace_id": row.workspace_id, "agent_id": row.agent_id, "app_id": row.app_id,
             "tenant_key": row.tenant_key, "bindings": bound[row.id],
             "created_at": users_service.as_utc(row.created_at).isoformat()} for row in rows]


def _drop_requests(db: Session, where: Any) -> None:
    """Binding requests (and their pairing rows) that match ``where``. Staged."""
    ids = db.scalars(select(ChannelPairing.pairing_id).where(where)).all()
    if ids:
        db.execute(delete(ApiPairing).where(ApiPairing.id.in_(ids)))
        db.execute(delete(ChannelPairing).where(ChannelPairing.pairing_id.in_(ids)))


def sweep(db: Session) -> None:
    """Drop what was recorded about binding requests whose pairing row is gone — expired,
    or confirmed by an account whose sessions ended since (staged). The number goes with
    it: nothing of a request outlives its ten minutes."""
    db.execute(delete(ChannelPairing).where(
        ChannelPairing.pairing_id.not_in(select(ApiPairing.id))))


# ── the channel's process ────────────────────────────────────────────────────────────


def resolve(db: Session, raw_key: str | None) -> Channel | None:
    """The active channel ``raw_key`` is the key of; None for anything else."""
    if not raw_key or not raw_key.startswith(KEY_PREFIX) or len(raw_key) > 128:
        return None
    row = db.scalars(select(Channel).where(Channel.key_hash == _hash(raw_key))).first()
    return row if row is not None and row.status == STATUS_ACTIVE else None


def require(db: Session, raw_key: str | None, request: Request) -> Channel:
    """The channel a request of the channel's process comes from — a valid key, sent from
    the host itself. Anything else is one 401."""
    row = resolve(db, raw_key) if is_local(request) else None
    if row is None:
        raise AppError(CODE_KEY_INVALID, "invalid channel key", status_code=401)
    return row


def require_sender(channel: Channel, subject: str | None) -> str:
    """``subject`` when it is a well-formed sender of this channel's application and
    organization."""
    if not subject_in(channel, subject):
        raise AppError(CODE_SENDER_INVALID,
                       "not a sender of this channel's application and organization",
                       status_code=422)
    return str(subject)


def open_request(db: Session, channel: Channel, *, subject: str, requested_from: str | None,
                 settings: Settings | None = None) -> tuple[ApiPairing, str]:
    """The channel asks, for one sender of its chat application, to be given the access
    credential of whoever confirms. A pairing row with ``origin = channel`` and a
    ten-letter code: the program's routes and page do not find it, ``collect`` here hands
    it over — with the number. One request per sender: a new one replaces what waited."""
    subject = require_sender(channel, subject)
    _drop_requests(db, (ChannelPairing.channel_id == channel.id)
                   & (ChannelPairing.subject == subject))
    row, device_code = api_access.start_pairing(
        db, client_name=channel.name, client_host=display_subject(subject),
        requested_from=requested_from, origin=api_access.ORIGIN_CHANNEL,
        code_length=BIND_CODE_LENGTH, settings=settings, commit=False)
    db.add(ChannelPairing(pairing_id=row.id, channel_id=channel.id, subject=subject))
    db.commit()
    return row, device_code


# ── the person in the console ────────────────────────────────────────────────────────


def request_for_code(db: Session, user_id: str,
                     code: str | None) -> tuple[ApiPairing, ChannelPairing, Channel]:
    """The open binding request a signed-in account entered the code of. A wrong code is
    counted against that ACCOUNT, in the window a program's user codes share."""
    waiting = login_guard.pairing_code_misses.retry_after(
        user_id, api_access.USER_CODE_MISS_LIMIT, api_access.USER_CODE_MISS_WINDOW_S)
    if waiting:
        raise login_guard.rate_limited_error(waiting, what="pairing-code")
    normalized = normalize_bind_code(code)
    found = None
    if normalized is not None:
        row = db.scalars(select(ApiPairing).where(
            ApiPairing.user_code == normalized,
            ApiPairing.status == api_access.STATUS_PENDING,
            ApiPairing.origin == api_access.ORIGIN_CHANNEL,
            ApiPairing.expires_at > api_access.clock.now())).first()
        fact = db.get(ChannelPairing, row.id) if row else None
        channel = db.get(Channel, fact.channel_id) if fact else None
        if row is not None and fact is not None and channel is not None \
                and channel.status == STATUS_ACTIVE:
            found = (row, fact, channel)
    if found is None:
        login_guard.pairing_code_misses.record(
            user_id, api_access.USER_CODE_MISS_LIMIT, api_access.USER_CODE_MISS_WINDOW_S)
        raise NotFoundError(
            CODE_BINDING_NOT_FOUND,
            "No binding request is waiting with this code — it may have expired; "
            "send the bot a message to get a new one")
    if found[0].seen_at is None:
        found[0].seen_at = api_access.clock.now()
        db.commit()
    return found


def describe(db: Session, pairing: ApiPairing, fact: ChannelPairing,
             channel: Channel, settings: Settings) -> dict[str, Any]:
    """What the binding page shows. All of it is the console's own knowledge — the request
    came with a registered channel's key — not a program's words."""
    agent = db.get(Agent, channel.agent_id)
    workspace = db.get(Workspace, channel.workspace_id)
    return {
        "code": format_bind_code(pairing.user_code),
        "channel": {"kind": channel.kind, "name": channel.name},
        "agent": {"id": channel.agent_id, "name": agent.name if agent else None},
        "workspace": {"id": channel.workspace_id, "name": workspace.name if workspace else None},
        "sender": display_subject(fact.subject),
        "requested_at": users_service.as_utc(pairing.created_at).isoformat(),
        "expires_at": users_service.as_utc(pairing.expires_at).isoformat(),
        "credential_ttl_seconds": settings.api_access_ttl_seconds,
    }


def require_environment(db: Session, user: User, channel: Channel) -> str:
    """The environment a binding is confirmed for: the channel's, and nothing the person
    chooses. An account without a grant to it cannot bind."""
    try:
        return api_access.require_workspace_access(db, user, channel.workspace_id)
    except AppError:
        raise AppError(CODE_ENVIRONMENT,
                       "Your account has no access to the environment this bot answers in",
                       status_code=403) from None


def require_confirmable(db: Session, pairing: ApiPairing, workspace_id: str) -> None:
    """At the provider's answer to a binding's confirmation: the channel is still there
    and the environment being confirmed is the channel's."""
    fact = db.get(ChannelPairing, pairing.id)
    channel = db.get(Channel, fact.channel_id) if fact else None
    if (fact is None or channel is None or channel.status != STATUS_ACTIVE
            or workspace_id != channel.workspace_id):
        raise AppError(api_access.CODE_PAIRING_EXPIRED,
                       "This binding request is no longer open — start again", status_code=410)


def number_for(db: Session, user: User, code: str | None) -> dict[str, Any]:
    """The number the account that CONFIRMED a binding request sends back in the chat.
    Only that account, only after the confirmation, only while the request is open. Made
    once, by a conditional write: two pages opened together read the same number."""
    normalized = normalize_bind_code(code)
    row = None
    if normalized is not None:
        row = db.scalars(select(ApiPairing).where(
            ApiPairing.user_code == normalized,
            ApiPairing.status == api_access.STATUS_APPROVED,
            ApiPairing.origin == api_access.ORIGIN_CHANNEL, ApiPairing.user_id == user.id,
            ApiPairing.expires_at > api_access.clock.now())).first()
    fact = db.get(ChannelPairing, row.id) if row else None
    channel = db.get(Channel, fact.channel_id) if fact else None
    if row is None or fact is None or channel is None:
        raise NotFoundError(CODE_BINDING_NOT_FOUND,
                            "Nothing confirmed by this account is waiting with this code")
    fresh = "".join(secrets.choice("0123456789") for _ in range(ECHO_DIGITS))
    db.execute(update(ChannelPairing)
               .where(ChannelPairing.pairing_id == fact.pairing_id, ChannelPairing.echo.is_(None))
               .values(echo=fresh))
    db.commit()
    db.refresh(fact)
    return {"number": fact.echo, "tries": max(0, ECHO_MISS_LIMIT - int(fact.echo_misses or 0)),
            "expires_at": users_service.as_utc(row.expires_at).isoformat(),
            "channel": {"kind": channel.kind, "name": channel.name},
            "sender": display_subject(fact.subject),
            "credential_ttl_seconds": get_settings().api_access_ttl_seconds}


# ── collecting ───────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AwaitingNumber:
    """Somebody confirmed in the console; the number has not been handed in (or has not
    been shown to them yet)."""
    interval: int


@dataclass(frozen=True)
class Bound:
    credential: ApiCredential
    raw: str
    user: User
    # the senders whose binding this confirmation ended: the same account's on this
    # channel. The channel's process tells them.
    replaced: tuple[str, ...]


def _spent(db: Session, pairing_id: str) -> AppError:
    db.execute(delete(ApiPairing).where(ApiPairing.id == pairing_id))
    db.execute(delete(ChannelPairing).where(ChannelPairing.pairing_id == pairing_id))
    db.commit()
    logger.warning("channel: binding request %s spent by wrong numbers", pairing_id)
    return AppError(api_access.CODE_PAIRING_DENIED,
                    "Too many wrong numbers — start again", status_code=410)


def _take_try(db: Session, pairing_id: str) -> int | None:
    """Take one of the request's five tries, BEFORE the number handed in is looked at: a
    conditional write, so numbers handed in together take their tries one after another
    whatever else serializes them, and no more than five are ever compared. Returns how
    many are taken now; None when none was left. Staged — the write holds the ledger
    until the caller commits."""
    taken = db.execute(
        update(ChannelPairing)
        .where(ChannelPairing.pairing_id == pairing_id,
               ChannelPairing.echo_misses < ECHO_MISS_LIMIT)
        .values(echo_misses=ChannelPairing.echo_misses + 1)
        .execution_options(synchronize_session=False)).rowcount
    if not taken:
        return None
    return db.scalar(select(ChannelPairing.echo_misses).where(
        ChannelPairing.pairing_id == pairing_id))


def _wrong(db: Session, pairing_id: str, taken: int) -> AppError:
    """The number handed in with try number ``taken`` was not the one: the request is
    spent with the last try."""
    if taken >= ECHO_MISS_LIMIT:
        return _spent(db, pairing_id)
    db.commit()
    return AppError(CODE_ECHO_WRONG, "That is not the number shown in the console",
                    {"tries": ECHO_MISS_LIMIT - taken}, status_code=403)


def _same(a: str, b: str) -> bool:
    """Constant-time equality of two strings, whatever characters they hold
    (``hmac.compare_digest`` takes ASCII strings or bytes only)."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def collect(db: Session, channel: Channel, device_code: str | None, number: str | None,
            subject: str | None, settings: Settings | None = None,
            ) -> Bound | api_access.Pending | AwaitingNumber:
    """One poll of the channel's process, for the sender whose message it is handling.

    ``Pending`` while nobody confirmed; ``AwaitingNumber`` once somebody did; the
    credential — once — when ``number`` is the one that person was shown. Everything is
    judged on ONE reading of the request, under the lock every account change takes, and
    the handover is one commit: the request spent, the credential, its binding, the
    record, and the end of what the sender and the account held before.

    A ``number`` that is not six ASCII digits is 422 ``channel.number_malformed`` and no
    try; a sender is compared as bytes, so one that is not ASCII is simply another
    sender."""
    current = settings or get_settings()
    if (not device_code or not device_code.startswith(api_access.DEVICE_PREFIX)
            or len(device_code) > 128):
        raise api_access.Invalid("not_a_device_code")
    if number and not _NUMBER.fullmatch(number):
        # Not six ASCII digits — full-width digits, another script's, a stray space: it
        # cannot be the number, so refusing it gives a guesser nothing, and it is the
        # channel process's mistake, not one of the person's five tries. Said before the
        # request is read: the answer is the same in every state of it.
        raise AppError(CODE_ECHO_MALFORMED, "the number is six ASCII digits", status_code=422)
    with users_service.account_mutation_lock():
        db.expire_all()
        row = db.scalars(select(ApiPairing).where(
            ApiPairing.device_hash == _hash(device_code))).first()
        fact = db.get(ChannelPairing, row.id) if row else None
        if (row is None or fact is None or row.origin != api_access.ORIGIN_CHANNEL
                or fact.channel_id != channel.id):
            raise api_access.Invalid("unknown_device_code")
        if not subject or not _same(subject, fact.subject):
            # the number counts only from the sender the request was opened for
            logger.warning("channel %s: a binding request was polled for another sender",
                           channel.id)
            raise AppError(CODE_SUBJECT_MISMATCH,
                           "this binding request was opened for another sender", status_code=403)
        now = api_access.clock.now()
        if users_service.as_utc(row.expires_at) <= now:
            _drop_requests(db, ChannelPairing.pairing_id == row.id)
            db.commit()
            raise AppError(api_access.CODE_PAIRING_EXPIRED,
                           "This binding request expired — start again", status_code=410)
        if row.status == api_access.STATUS_DENIED:
            _drop_requests(db, ChannelPairing.pairing_id == row.id)
            db.commit()
            raise AppError(api_access.CODE_PAIRING_DENIED,
                           "The request was declined in the console", status_code=410)
        interval = current.api_access_pairing_interval_seconds
        if row.status != api_access.STATUS_APPROVED:
            return api_access.Pending(interval=interval)
        if not number or fact.echo is None:
            # no number was shown yet: nothing handed in can be the number
            return AwaitingNumber(interval=interval)
        pairing_id, shown = row.id, fact.echo
        taken = _take_try(db, pairing_id)
        if taken is None:
            raise _spent(db, pairing_id)
        if not _same(number, shown):
            raise _wrong(db, pairing_id, taken)
        try:
            # the binding(s) this one replaces are ended below, in this commit: they do
            # not count against the account's limit
            credential, raw, user = api_access.hand_over(
                db, row, current, freed=freed_by(db, row.id, row.user_id))
        except api_access.Declined as declined:
            db.execute(delete(ChannelPairing).where(ChannelPairing.pairing_id == fact.pairing_id))
            db.commit()
            raise declined.error from None
        if credential.workspace_id != channel.workspace_id:
            # confirmed for another environment than the channel's: not a binding
            db.rollback()
            _drop_requests(db, ChannelPairing.pairing_id == fact.pairing_id)
            db.commit()
            raise AppError(api_access.CODE_PAIRING_DENIED,
                           "The confirmation is no longer valid — start again", status_code=410)
        replaced = _end_earlier(db, channel, subject=fact.subject, user_id=user.id)
        db.add(ChannelBinding(credential_id=credential.id, channel_id=channel.id,
                              subject=fact.subject, user_id=user.id))
        _record(db, EVENT_BOUND, channel, channel_id=channel.id, subject=fact.subject,
                user_id=user.id, username=user.username, credential_id=credential.id)
        db.execute(delete(ChannelPairing).where(ChannelPairing.pairing_id == fact.pairing_id))
        db.commit()
    logger.info("channel %s: credential %s of account %s bound to sender %s (replaced %d)",
                channel.id, credential.id, user.id, display_subject(fact.subject), len(replaced))
    return Bound(credential=credential, raw=raw, user=user, replaced=replaced)


def freed_by(db: Session, pairing_id: str, user_id: str | None) -> int:
    """How many of the account's credentials the binding request ``pairing_id`` ends when
    it is handed over to ``user_id``: the account's own on that channel — with the
    request's sender or with another (`_end_earlier`). A binding the sender holds with
    ANOTHER account is ended too, but frees nothing of this account's."""
    fact = db.get(ChannelPairing, pairing_id)
    if fact is None or not user_id:
        return 0
    held = db.scalars(select(ChannelBinding.credential_id).where(
        ChannelBinding.channel_id == fact.channel_id, ChannelBinding.user_id == user_id)).all()
    if not held:
        return 0
    return db.scalar(select(func.count()).select_from(ApiCredential).where(
        ApiCredential.id.in_(list(held)), ApiCredential.user_id == user_id)) or 0


def _end_earlier(db: Session, channel: Channel, *, subject: str,
                 user_id: str) -> tuple[str, ...]:
    """End what this sender held on the channel, and what this ACCOUNT held there with
    other senders; returns those other senders. Staged."""
    earlier = db.scalars(select(ChannelBinding).where(
        ChannelBinding.channel_id == channel.id,
        (ChannelBinding.subject == subject) | (ChannelBinding.user_id == user_id))).all()
    if not earlier:
        return ()
    why = {b.credential_id: (WHY_REPLACED_BY_SENDER if b.subject == subject
                             else WHY_REPLACED_BY_ACCOUNT) for b in earlier}
    others = tuple(sorted({b.subject for b in earlier if b.subject != subject}))
    credentials = db.scalars(select(ApiCredential).where(ApiCredential.id.in_(list(why)))).all()
    gone = {c.id for c in credentials}
    users_service.forget_kept(db, credentials=credentials, why=why)
    for binding in earlier:
        if binding.credential_id not in gone:
            # A binding whose credential is already gone. The two go together everywhere,
            # so something went wrong elsewhere: the more reason to record its end.
            logger.warning("channel %s: a binding of credential %s had lost its credential",
                           channel.id, binding.credential_id)
            user = db.get(User, binding.user_id)
            _record(db, EVENT_ENDED, channel, channel_id=channel.id, subject=binding.subject,
                    user_id=binding.user_id, username=user.username if user else "",
                    credential_id=binding.credential_id, reason=why[binding.credential_id])
            db.delete(binding)
    db.flush()
    return others


# ── a turn ───────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Via:
    """The channel a ``/v1`` call came through, when its credential was confirmed for one."""

    channel_id: str
    kind: str
    agent_id: str
    subject: str


def admit(db: Session, access: api_access.Access, raw_key: str | None,
          subject: str | None, request: Request) -> Via | None:
    """Whether a valid credential may be used the way this request uses it.

    * a program's credential, no channel key → None (an ordinary ``/v1`` call);
    * a credential confirmed for a channel → that channel's key, sent from the host
      itself, and the sender it was confirmed for must both come with it;
    * a channel key with anything else → refused.

    Every refusal is the one 401 of ``/v1`` except a sender that is not the binding's:
    that one is the channel process's own mistake and says so (403)."""
    row = db.get(ApiCredential, access.credential_id)
    binding = db.get(ChannelBinding, access.credential_id)
    for_channel = row is not None and row.origin == api_access.ORIGIN_CHANNEL
    refused = AppError(api_access.CODE_INVALID, "invalid or expired access credential",
                       status_code=401, headers={"WWW-Authenticate": "Bearer"})
    if not for_channel and binding is None:
        if raw_key:
            raise refused  # a channel key does not go with a credential of another kind
        return None
    channel = resolve(db, raw_key) if is_local(request) else None
    if (binding is None or not for_channel or channel is None
            or channel.id != binding.channel_id or binding.user_id != access.user_id
            or access.workspace_id != channel.workspace_id):
        raise refused
    if not subject or not _same(subject, binding.subject):
        logger.warning("channel %s: credential %s presented for another sender",
                       channel.id, access.credential_id)
        raise AppError(CODE_SUBJECT_MISMATCH,
                       "this credential was confirmed for another sender", status_code=403)
    return Via(channel_id=channel.id, kind=channel.kind, agent_id=channel.agent_id,
               subject=binding.subject)


def label_of(db: Session, credential_id: str) -> dict[str, Any] | None:
    """What the access-credential list says about a credential confirmed for a channel."""
    binding = db.get(ChannelBinding, credential_id)
    channel = db.get(Channel, binding.channel_id) if binding else None
    if binding is None or channel is None:
        return None
    return {"kind": channel.kind, "name": channel.name, "agent_id": channel.agent_id,
            "sender": display_subject(binding.subject)}
