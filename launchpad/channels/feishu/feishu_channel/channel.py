"""What the bot does with a message. Nothing here knows the platform's SDK: a message
comes in as ``Incoming``, replies go out through a ``Messenger``.

Per message:

    not this application / organization, not a person      ignored (a WARNING names the
                                                            organization once)
    a group                                                one fixed sentence, no data
    not text                                               one fixed sentence
    older than ten minutes (a re-push after an outage)     "send it again", no data
    not bound, text                                        open a binding request; the
                                                            question is not forwarded or kept
    not bound, six digits, a request waiting               hand the number in, for THIS sender
    bound                                                  the turn, as that person
    解绑                                                    at once, ahead of a turn under way

A sender's messages are handled in the order they came. The answer of a turn is sent only
after the credential was asked about once more: a binding that ended while the turn ran
gets no answer.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol

from . import texts
from .launchpad import Launchpad
from .store import Store

log = logging.getLogger("feishu-channel")

MAX_AGE_SECONDS = 600
TURN_TIMEOUT_SECONDS = 300
MAX_ANSWER_CHARS = 30000
# Six ASCII digits. Not `\d`: that is every script's digits, and the back end takes ASCII.
NUMBER = re.compile(r"[0-9]{6}", re.ASCII)
# How long to wait before asking the back end again when it could not be asked (it was
# unreachable, busy or failing): about three seconds in all, then the sender is told.
ASK_AGAIN_AFTER = (0, 1, 2)
# a sender id as the platform writes one: no separator of ours, nothing unprintable
OPEN_ID = re.compile(r"[A-Za-z0-9_\-]{1,128}", re.ASCII)


def number_in(text: str) -> str | None:
    """The six digits a sender typed, as ASCII. An input method in full-width mode types
    `４８２９１３`: compatibility forms are folded first. Another script's digits are not a
    number here — the sender is shown the instructions again."""
    folded = unicodedata.normalize("NFKC", text).strip()
    return folded if NUMBER.fullmatch(folded) else None


@dataclass(frozen=True)
class Incoming:
    """One ``im.message.receive_v1`` event, reduced to what the bot acts on."""

    app_id: str            # the event header's application
    header_tenant: str     # the event header's organization
    sender_tenant: str     # the sender's own organization
    sender_type: str       # user | bot
    open_id: str
    chat_type: str         # p2p | group
    message_type: str
    message_id: str
    created_ms: int
    text: str


class Messenger(Protocol):
    def reply(self, message_id: str, text: str, uuid: str) -> None: ...
    def notify(self, open_id: str, text: str, uuid: str) -> None: ...


def _uuid(*parts: str) -> str:
    """A stable id for one outgoing message: the platform sends at most one message per
    id within an hour, so a reply repeated after a crash is not shown twice."""
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:40]


class Channel:
    def __init__(self, *, app_id: str, tenant_key: str | None, agent_id: str,
                 launchpad: Launchpad, store: Store, messenger: Messenger,
                 clock=time.time, workers: int = 8, pool: Any = None,
                 sleep=time.sleep) -> None:
        self.app_id, self.tenant_key, self.agent_id = app_id, tenant_key, agent_id
        self.launchpad, self.store, self.messenger, self.clock = launchpad, store, messenger, clock
        self.sleep = sleep
        self.pool = pool or ThreadPoolExecutor(max_workers=workers, thread_name_prefix="turn")
        self.order: dict[str, threading.Lock] = {}
        self.order_guard = threading.Lock()
        self.strangers: set[str] = set()

    # ── which events count ───────────────────────────────────────────────────────────

    def accepts(self, event: Incoming) -> bool:
        """An event of THIS application, from a person of THIS organization. Everything
        else is dropped without an answer."""
        if event.sender_type != "user" or event.app_id != self.app_id or not event.open_id:
            return False
        tenant = event.sender_tenant
        if not self.tenant_key or tenant != self.tenant_key or event.header_tenant != tenant:
            if tenant not in self.strangers and len(self.strangers) < 32:
                self.strangers.add(tenant)
                log.warning("a message from organization %s was ignored: the channel is "
                            "registered for %s", tenant or "(none)", self.tenant_key or "none yet")
            return False
        return True

    def subject(self, event: Incoming) -> str:
        return f"{self.app_id}:{event.sender_tenant}:{event.open_id}"

    # ── the platform's side: returns at once ─────────────────────────────────────────

    def on_event(self, event: Incoming) -> bool:
        """Take one delivered event; True when it will be handled. Called on the SDK's
        loop: it records the message and returns — the platform wants its answer within
        three seconds, a turn takes as long as it takes."""
        if not self.accepts(event):
            return False
        if not self.store.first_time(event.message_id):
            log.info("message %s: delivered again, taken once", event.message_id)
            return False
        self.pool.submit(self._safely, event)
        return True

    def _safely(self, event: Incoming) -> None:
        subject = self.subject(event)
        try:
            if self._is_unbind(event):
                return self._unbind(event, subject)   # not behind a turn under way
            with self.order_guard:
                turn = self.order.setdefault(subject, threading.Lock())
            with turn:
                self._handle(event, subject)
        except Exception:  # noqa: BLE001 — one failed message must not end the process
            log.exception("message %s failed", event.message_id)

    # ── one message ──────────────────────────────────────────────────────────────────

    def _say(self, event: Incoming, text: str, what: str = "reply") -> None:
        self.messenger.reply(event.message_id, text, _uuid(event.message_id, what))

    def _is_unbind(self, event: Incoming) -> bool:
        return (event.chat_type == "p2p" and event.message_type == "text"
                and event.text.strip() in texts.COMMANDS_UNBIND)

    def _unbind(self, event: Incoming, subject: str) -> None:
        bound = self.store.binding(subject)
        self.store.drop_pending(subject)
        if bound is None:
            return self._say(event, texts.NOTHING_BOUND)
        # "Unbound" is said when the back end said so (or that the credential is over
        # already). When it cannot be asked the binding is still there, in the ledger and
        # on the API access page: the credential is kept here so that the sender can
        # unbind again, and the sender is told the truth.
        status = 0
        for wait in ASK_AGAIN_AFTER:
            if wait:
                self.sleep(wait)
            status, _answer = self.launchpad.call(
                "POST", "/v1/auth/logout", credential=bound["credential"], subject=subject)
            if status in (200, 401):
                break
        if status not in (200, 401):
            log.warning("sender …%s: unbinding credential %s was not answered (%s)",
                        subject[-6:], bound["credential_id"], status)
            return self._say(event, texts.UNBIND_FAILED)
        self.store.forget(subject)
        log.info("sender …%s unbound credential %s", subject[-6:], bound["credential_id"])
        self._say(event, texts.UNBOUND)

    def _handle(self, event: Incoming, subject: str) -> None:
        if event.chat_type != "p2p":
            return self._say(event, texts.GROUP)
        if event.message_type != "text":
            return self._say(event, texts.TEXT_ONLY)
        if self.clock() - event.created_ms / 1000 > MAX_AGE_SECONDS:
            return self._say(event, texts.LATE)
        text = event.text.strip()
        bound = self.store.binding(subject)
        if bound is None:
            return self._bind(event, subject, text)
        if text in texts.COMMANDS_HELP:
            return self._say(event, texts.HELP)
        if text in texts.COMMANDS_WHOAMI:
            status, me = self._me(bound, subject)
            if status == 401:
                return self._ended(event, subject, bound)
            if status != 200:
                return self._say(event, texts.UNAVAILABLE)
            return self._say(event, texts.WHOAMI.format(
                username=me.get("username"), expires=me.get("expires_at")))
        if text in texts.COMMANDS_NEW:
            self.store.set_session(subject, None)
            return self._say(event, texts.NEW)
        if not text:
            return self._say(event, texts.HELP)
        self._turn(event, subject, bound, text)

    def _me(self, bound: dict[str, Any], subject: str) -> tuple[int, dict[str, Any]]:
        return self.launchpad.call("GET", "/v1/me", credential=bound["credential"],
                                   subject=subject)

    def _still_bound(self, bound: dict[str, Any], subject: str) -> bool | None:
        """Whether the credential still stands — asked again after a turn, before its
        answer is sent. True; False when the back end says it is over (401); None when
        the back end could not be asked (unreachable, busy, failing — asked three
        times): that is not an ended binding."""
        for wait in ASK_AGAIN_AFTER:
            if wait:
                self.sleep(wait)
            status, _me = self._me(bound, subject)
            if status == 200:
                return True
            if status == 401:
                return False
        log.warning("sender …%s: credential %s could not be confirmed before the answer (%s)",
                    subject[-6:], bound["credential_id"], status)
        return None

    def _turn(self, event: Incoming, subject: str, bound: dict[str, Any], text: str) -> None:
        body: dict[str, Any] = {"prompt": text}
        if bound["session_id"]:
            body["session_id"] = bound["session_id"]
        status, answer = self.launchpad.call(
            "POST", f"/v1/agents/{self.agent_id}/invoke", body,
            credential=bound["credential"], subject=subject, timeout=TURN_TIMEOUT_SECONDS)
        log.info("turn sender=…%s credential=%s agent=%s status=%s", subject[-6:],
                 bound["credential_id"], self.agent_id, status)
        if status == 200:
            # the turn may have run for minutes: is the binding still there? One that
            # ended meanwhile (unbound, revoked, signed out, disabled) gets no answer
            if self.store.binding(subject) is None:
                return self._ended(event, subject, bound)
            standing = self._still_bound(bound, subject)
            if standing is False:
                return self._ended(event, subject, bound)
            if standing is None:
                # not sent — nobody confirmed the binding — and not forgotten either
                return self._say(event, texts.ANSWER_HELD)
            if answer.get("session_id"):
                self.store.set_session(subject, answer["session_id"])
            said = str(answer.get("text") or "")
            if len(said) > MAX_ANSWER_CHARS:
                said = said[:MAX_ANSWER_CHARS] + texts.TRUNCATED
            return self._say(event, said, "answer")
        if status == 401:
            return self._ended(event, subject, bound)
        if status == 429:
            return self._say(event, texts.BUSY)
        if status == 0:
            return self._say(event, texts.UNAVAILABLE)
        if status == 403:
            # the back end says this credential is not this sender's: this process's own
            # mistake. Nothing is answered with it.
            log.error("credential %s was refused for sender …%s", bound["credential_id"],
                      subject[-6:])
        if status in (404, 409) and bound["session_id"]:
            self.store.set_session(subject, None)   # that conversation is over
        self._say(event, texts.FAILED.format(code=str(answer.get("code") or status)[:64]))

    def _ended(self, event: Incoming, subject: str, bound: dict[str, Any]) -> None:
        self.store.forget(subject)
        log.info("sender …%s: credential %s is over", subject[-6:], bound["credential_id"])
        self._say(event, texts.ENDED)

    # ── binding ──────────────────────────────────────────────────────────────────────

    def _instructions(self, waiting: dict[str, Any], subject: str) -> str:
        return texts.BIND.format(page=waiting["page"], code=waiting["code"],
                                 tail="…" + subject[-6:])

    def _bind(self, event: Incoming, subject: str, text: str) -> None:
        waiting = self.store.pending(subject)
        number = number_in(text)
        if waiting is not None and number is not None:
            return self._hand_in(event, subject, waiting, number)
        if waiting is not None and text not in texts.COMMANDS_BIND:
            # a request is waiting: say the same code again, do not replace it (a question
            # typed between the confirmation and the number must not spend it)
            return self._say(event, self._instructions(waiting, subject))
        status, answer = self.launchpad.call("POST", "/v1/channel/bindings",
                                             {"sender": subject})
        if status != 200:
            log.warning("binding request for …%s refused: %s %s", subject[-6:], status,
                        answer.get("code"))
            return self._say(event, texts.UNAVAILABLE)
        waiting = {"device_code": answer["device_code"], "code": answer["code"],
                   "page": answer["page"]}
        self.store.wait_for(subject, waiting["device_code"], waiting["code"],
                            int(answer.get("expires_in") or 600), waiting["page"])
        self._say(event, self._instructions(waiting, subject))

    def _hand_in(self, event: Incoming, subject: str, waiting: dict[str, Any],
                 number: str) -> None:
        # the back end is told which sender typed the number: it counts only from the one
        # the request was opened for
        status, answer = self.launchpad.call(
            "POST", "/v1/channel/bindings/token",
            {"device_code": waiting["device_code"], "number": number}, subject=subject)
        if status == 200 and answer.get("access_token"):
            self.store.bind(subject, answer["access_token"], answer)
            log.info("sender …%s bound: credential %s of account %s", subject[-6:],
                     answer.get("credential_id"), answer.get("username"))
            # WHOSE account it is: the only sign that somebody else confirmed the request
            self._say(event, texts.BOUND.format(username=answer.get("username"),
                                                expires=answer.get("expires_at")))
            return self._notify_replaced(answer.get("replaced") or [],
                                         str(answer.get("credential_id")), bound=subject)
        code = answer.get("code")
        if status == 202:
            return self._say(event, texts.NOT_CONFIRMED)
        if status == 403 and code == "channel.number_wrong":
            tries = (answer.get("detail") or {}).get("tries", 0)
            return self._say(event, texts.NUMBER_WRONG.format(tries=tries))
        if status in (404, 410) or (status == 403 and code == "channel.sender_mismatch"):
            # the back end says this request is over (expired, declined, spent, unknown)
            self.store.drop_pending(subject)
            return self._say(event, texts.REQUEST_OVER)
        # Anything else — unreachable, busy, failing, an answer this process does not
        # know — says nothing about the request: it is kept (the person entered a
        # password for it) and the sender is asked to send the number again.
        log.warning("handing a number in for …%s was not answered: %s %s", subject[-6:],
                    status, str(code)[:64])
        self._say(event, texts.NUMBER_FORMAT if status == 422 else texts.UNAVAILABLE)

    def _notify_replaced(self, subjects: list[str], credential_id: str, *,
                         bound: str) -> None:
        """Tell the senders the back end named — and only those — that the account they
        were bound to is bound elsewhere now. The one message nobody asked for: sent to a
        well-formed sender of this application and organization, once, and never to the
        sender who has just bound (``bound``)."""
        prefix = f"{self.app_id}:{self.tenant_key}:"
        told: set[str] = set()
        for subject in subjects:
            if not isinstance(subject, str) or not subject.startswith(prefix):
                continue
            open_id = subject[len(prefix):]
            if (subject == bound or subject in told or not open_id
                    or not OPEN_ID.fullmatch(open_id)):
                continue
            told.add(subject)
            self.store.forget(subject)
            try:
                self.messenger.notify(open_id, texts.REPLACED,
                                      _uuid(credential_id, subject, "replaced"))
                log.info("sender …%s was told its binding ended", subject[-6:])
            except Exception:  # noqa: BLE001 — the binding stands whether or not it is told
                log.exception("telling sender …%s failed", subject[-6:])
