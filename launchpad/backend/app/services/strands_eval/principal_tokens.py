"""The evaluation worker's side of WHOSE turns a replay sends (contract I9 v3 —
amendment 16 in docs/cn/interfaces/policy-principal-contracts.md).

A replay the platform runs — an evaluation run's scenarios, a persona scenario, a canary's
traffic, an optimiser's rollouts — acts as the person who started it: the tested agent's
Gateway tool calls are decided by the policies that apply to THAT person, and its calls to
COA are authorised as THAT person. The worker holds no identity of its own to lend. The hub
keeps the job's credential in ``evaluations/<job_id>/tokens.json`` (the key is derived from
the job id here — nothing in a job names a file) and re-issues it while the job runs::

    {"schema": "launchpad.policy.eval-tokens/3", "job_id", "written_at",
     "token": "<the hub's principal token: p = the initiator (a user), sid = the job>",
     "coa":   {"tools", "gateway", "caller", "token": "<the initiator's COA access token>"},
     "ended": {"code", "message"}}

A job says which parts its turns must carry — ``spec["replay_identity"] = {"principal":
bool, "coa": bool}`` (the hub decides: a target whose Gateway no policy engine governs needs
no principal token, a target that cannot reach COA needs no COA token). **Before EVERY turn
the worker reads the file** — one object read, beside the cancel marker it reads at the same
moment — and puts the parts into ``launchpad_meta`` exactly as the hub's own invoke chain
does for a person's turn: ``principal`` and ``coa`` (``caller.sessionId`` / ``caller.turn``
filled in per turn). Reading every time is what makes the hub's word final at once:
the turn after the file says ``ended`` is not sent (reading again
only when a held token has two minutes left would let a replay go on for up to 13 minutes
after its initiator was disabled). A job that needs NO part reads the file as well: the hub
ends such a job through it when the tested agent comes to need one.

**A part the job needs and the file does not hold — never issued, expired and not renewed,
ended by the hub because the initiator may not act any more — refuses the turn**
(:class:`ReplayIdentityError`): it is not sent. There is no token-less turn and no other
identity to fall back to; a system principal token (what a hub that issues one
``System::"eval"`` token per job writes) is refused like no token. A file that cannot be
READ (the bucket did not answer) is not "no file": what was read at most
``CONFIRM_GRACE_S`` ago still stands, and after that the turn is refused — the worker
never sends on a word it could not confirm for longer than that.
The retired spec flag ``principal_tokens`` is read by nothing.

The credential is bearer material: never logged, never copied into an invocation line, a
result, an artefact or a span; only the job id and a reason code are ever written.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Mapping
from typing import Any

SPEC_FLAG = "replay_identity"
# the flag of a hub that issues one System::"eval" token per job ({"key": …})
RETIRED_SPEC_FLAG = "principal_tokens"
SCHEMA = "launchpad.policy.eval-tokens/3"
# ``policy.contracts.EVAL_TOKENS_KEY`` — repeated because the worker zip cannot import
# ``app.*``; a test keeps the two equal
TOKENS_KEY = "evaluations/{job_id}/tokens.json"
# how long the last successful read of the file stands for while the bucket cannot be read
CONFIRM_GRACE_S = 30
# The first worker release that sends a replay as its initiator and refuses a turn without
# the credential; an older one sends a system token or none (the hub hands it no replay).
SINCE_WORKER_VERSION = (1, 2, 0)
# `error_kind` of a session the worker did not send for this reason (never "infrastructure":
# nothing was wrong with the target, and a retry would not help)
ERROR_KIND = "identity"
# `coa/caller-ref.entry` of a replayed turn (display only)
CALLER_ENTRY = "replay"
_TURN_CHARS = 64

CODE_UNSTATED = "evaluation.replay_identity_unstated"
CODE_UNAVAILABLE = "evaluation.replay_credential_unavailable"
CODE_EXPIRED = "evaluation.replay_credential_expired"
CODE_ENDED = "evaluation.replay_credential_ended"
CODE_UNCONFIRMED = "evaluation.replay_credential_unconfirmed"

log = logging.getLogger("launchpad.eval.worker")


class ReplayIdentityError(RuntimeError):
    """A replayed turn that cannot be sent as its initiator. It is not sent at all."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def tokens_key(job_id: str) -> str:
    return TOKENS_KEY.format(job_id=job_id)


def marker(*, principal: bool, coa: bool) -> dict[str, bool]:
    """``spec["replay_identity"]`` as the hub writes it."""
    return {"principal": bool(principal), "coa": bool(coa)}


def stated(spec: Mapping[str, Any] | None) -> dict[str, bool] | None:
    """The job's marker, or ``None`` when the spec does not carry a well-formed one."""
    flag = (spec or {}).get(SPEC_FLAG)
    if (not isinstance(flag, Mapping) or set(flag) != {"principal", "coa"}
            or not all(isinstance(flag[name], bool) for name in ("principal", "coa"))):
        return None
    return {"principal": flag["principal"], "coa": flag["coa"]}


def version_tuple(version: Any) -> tuple[int, ...] | None:
    """``(1, 2, 0)`` from ``"1.2.0"`` (or from a ``"1.2.0-<digest>"`` release tag)."""
    head = str(version or "").split("-", 1)[0]
    try:
        parts = tuple(int(part) for part in head.split("."))
    except ValueError:
        return None
    return parts if len(parts) == 3 else None


def worker_carries_initiator(release: Any) -> bool:
    """Whether a worker of ``release`` sends a replay as its initiator (an older one sends
    the retired system token, or — handed this hub's file — nothing)."""
    version = version_tuple(release)
    return version is not None and version >= SINCE_WORKER_VERSION


def _claims(token: Any) -> dict[str, Any]:
    """A token's claims, read without trust (the Gateway and COA verify)."""
    try:
        segment = str(token).split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except Exception:  # noqa: BLE001
        return {}
    return claims if isinstance(claims, dict) else {}


def _exp(token: Any) -> float | None:
    exp = _claims(token).get("exp")
    return float(exp) if isinstance(exp, int | float) and not isinstance(exp, bool) else None


def _user_principal(token: Any) -> bool:
    principal = _claims(token).get("p")
    return isinstance(principal, dict) and principal.get("kind") == "user"


class JobTokens:
    """One job's credential file, read before every turn."""

    def __init__(self, read: Callable[[str], bytes | None], job_id: str, needs: dict[str, bool],
                 *, clock: Callable[[], float] = time.time) -> None:
        self._read = read
        self._job_id = job_id
        self._key = tokens_key(job_id)
        self._needs = dict(needs)
        self._clock = clock
        self._lock = threading.Lock()
        self._confirmed_at: float | None = None  # when the file was last read
        self._token: str | None = None
        self._coa: dict[str, Any] | None = None
        self._ended: tuple[str, str] | None = None
        self._unconfirmed = False  # the file could not be read for longer than the grace

    def _load(self) -> None:
        """Read the file. An ended credential stays ended whatever is read later; a read
        that FAILS keeps what the last one found for ``CONFIRM_GRACE_S`` and then holds
        nothing."""
        if self._ended is not None:
            return
        try:
            raw = self._read(self._key)
        except Exception:  # noqa: BLE001 — the bucket did not answer
            confirmed = self._confirmed_at
            if confirmed is None or self._clock() - confirmed > CONFIRM_GRACE_S:
                self._token, self._coa, self._confirmed_at = None, None, None
                self._unconfirmed = True
            return
        self._confirmed_at, self._unconfirmed = self._clock(), False
        self._token, self._coa = None, None
        try:
            data = json.loads(raw) if raw else None
        except Exception:  # noqa: BLE001 — not JSON = nothing held; the turn is refused
            data = None
        if (not isinstance(data, dict) or data.get("schema") != SCHEMA
                or data.get("job_id") != self._job_id):
            return  # no file, a file of another job, or one of another schema
        ended = data.get("ended")
        if isinstance(ended, dict):
            self._ended = (str(ended.get("code") or CODE_ENDED)[:96],
                           str(ended.get("message") or "")[:400])
            return
        token = data.get("token")
        # a system principal is not somebody: a file that names one holds no token
        if isinstance(token, str) and token and _user_principal(token):
            self._token = token
        coa = data.get("coa")
        if (isinstance(coa, dict) and isinstance(coa.get("token"), str) and coa["token"]
                and isinstance(coa.get("tools"), str) and coa["tools"]
                and isinstance(coa.get("gateway"), str) and coa["gateway"]
                and isinstance(coa.get("caller"), dict)):
            self._coa = {"tools": coa["tools"], "gateway": coa["gateway"],
                         "caller": dict(coa["caller"]), "token": coa["token"]}

    def _left(self, token: str | None) -> float:
        exp = _exp(token) if token else None
        return float("-inf") if exp is None else exp - self._clock()

    def _refuse(self, part: str, token: str | None) -> ReplayIdentityError:
        what = ("the principal token the Gateway decides by" if part == "principal"
                else "the initiator's COA access token")
        if token is not None:
            return ReplayIdentityError(
                CODE_EXPIRED,
                f"{what} expired and the console did not renew it for job {self._job_id} "
                "— the turn was not sent; start the evaluation again")
        return ReplayIdentityError(
            CODE_UNAVAILABLE,
            f"job {self._job_id} holds no {what.removeprefix('the ')} — the turn was not "
            "sent (a replay is only ever sent as the person who started it)")

    def parts(self) -> tuple[str | None, dict[str, Any] | None]:
        """``(principal token | None, COA delegation | None)`` for one turn — each part the
        job needs, valid now. Raises :class:`ReplayIdentityError` when a needed part cannot
        be had; a part the job does not need is never sent, whatever the file holds."""
        with self._lock:
            self._load()
            if self._ended is not None:
                code, message = self._ended
                raise ReplayIdentityError(
                    code, message or "the console ended this job's replay credential — the "
                                     "turn was not sent")
            if self._unconfirmed:
                raise ReplayIdentityError(
                    CODE_UNCONFIRMED,
                    f"the credential file of job {self._job_id} could not be read for "
                    f"more than {CONFIRM_GRACE_S} s, so nothing says the replay may still "
                    "be sent as the person who started it — the turn was not sent")
            token = self._token if self._needs["principal"] else None
            coa = self._coa if self._needs["coa"] else None
            if self._needs["principal"] and self._left(token) <= 0:
                raise self._refuse("principal", token)
            if self._needs["coa"] and self._left((coa or {}).get("token")) <= 0:
                raise self._refuse("coa", (coa or {}).get("token"))
            return token, (dict(coa, caller=dict(coa["caller"])) if coa else None)


_JOBS: weakref.WeakKeyDictionary[Any, JobTokens] = weakref.WeakKeyDictionary()
_JOBS_LOCK = threading.Lock()


def for_sink(spec: dict[str, Any], sink: Any) -> JobTokens | None:
    """The job's :class:`JobTokens` (one per sink, dropped with it) — also for a job that
    says no part is needed: the hub ends such a job through the same file. ``None`` for a
    job that says nothing (a hand-built job: the hub's executors refuse to dispatch a replay
    without the marker — ``executor.require_replay_identity``)."""
    needs = stated(spec)
    if needs is None:
        return None
    with _JOBS_LOCK:
        held = _JOBS.get(sink)
        if held is None:
            held = JobTokens(sink.read_object, str(sink.job.job_id), needs)
            _JOBS[sink] = held
        return held


def _turn_ref(job_id: str) -> str:
    """``coa/caller-ref.turn`` of one replayed turn: names the job (COA's audit row and
    trace history then say which replay a call belonged to) and is unique per turn."""
    nonce = uuid.uuid4().hex[:8]
    room = _TURN_CHARS - len("replay::") - len(nonce)
    safe = "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in job_id)[:room]
    return f"replay:{safe}:{nonce}"


def with_identity(session: dict[str, Any], tokens: JobTokens | None, *,
                  job_id: str) -> dict[str, Any]:
    """The session as one turn sends it: ``launchpad_meta.principal`` / ``.coa`` = the job's
    credential (copies — nothing lands on the job spec or the invocation line). A job that
    needs no part sends none: whatever a session's own ``launchpad_meta`` says under those
    two names is dropped. Raises :class:`ReplayIdentityError` — the turn is then
    not sent."""
    meta = dict(session.get("launchpad_meta") or {})
    # never what a job spec put there itself: the credential is the file's or nothing
    carried = [meta.pop(name, None) for name in ("principal", "coa")]
    if tokens is None:
        if all(value is None for value in carried):
            return session
        return {**session, "launchpad_meta": meta or None}
    token, coa = tokens.parts()
    if token is not None:
        meta["principal"] = token
    if coa is not None:
        coa["caller"] = {**coa["caller"], "sessionId": str(session["session_id"]),
                         "turn": _turn_ref(job_id), "entry": CALLER_ENTRY}
        meta["coa"] = coa
    return {**session, "launchpad_meta": meta}
