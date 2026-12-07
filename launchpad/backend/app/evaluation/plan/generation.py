"""The background generation of one evaluation-plan source.

``start`` records the request on an ``eval_plan_sources`` row (``queued``) and returns;
``run`` — one daemon thread per row, at most ``MAX_CONCURRENT`` at once — walks four
stages and writes each onto the row, so the wizard can show where it is:

1. ``collect``  — the Agent's stored spec, the snapshot of its runtime tool names and the
   text of the seed conversations (ledger reads only). The conversations were held to the
   caller's own at ``start`` AND are held to the creator's own again here, with the
   creator's account as the ledger has it NOW: the task reads for the person who started
   it, never with a reach of its own (``services/session_visibility``);
2. ``generate`` — one model call on the ``agent_default`` model role, through the hub's
   single chat-model constructor (``aws_clients.build_chat_model``, for the caller's
   principal);
3. ``validate`` — ``prompts.normalise`` then the source gate ``source.validate`` (shape,
   list rules and the checks the drafted plan would meet). A refused answer is sent back
   ONCE with its errors (stage ``generate`` again, ``attempts`` 2); a second refusal fails
   the row with the errors in ``error_detail``;
4. ``draft``    — the content, its hash and the platform's first plan revision are stored;
   the row is ``ready``.

Nothing here touches AWS except the model call, and nothing is created in the
workspace: the dataset and the evaluators exist only after the person confirms the plan
(``assets``). A generation a restart cut short is failed honestly at startup
(``sweep_interrupted``) — the person starts it again from the wizard.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.secret_mask import clip
from app.evaluation.plan import assets, prompts, tool_catalog
from app.evaluation.plan import source as source_contract
from app.evaluation.plan.models import EvalPlanSource
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.schemas import model_catalog
from app.services import creators, session_visibility

logger = logging.getLogger("launchpad.evaluation.plan.generation")

MAX_CONCURRENT = 2          # model calls of this kind running at once on the hub
MAX_ATTEMPTS = 2            # the first answer, and one retry with its errors
MAX_SEED_SESSIONS = prompts.MAX_SEED_SESSIONS
MAX_SEED_TURNS = 40         # thread items read per seed conversation
MAX_OUTPUT_TOKENS = 8_000
MODEL_READ_TIMEOUT_S = 300
TEMPERATURE = 0.2
ACTIVE = ("queued", "generating")
STAGES = ("collect", "generate", "validate", "draft")

INTERRUPTED = "interrupted by a backend restart — start the generation again"

# (model_id, system prompt, user prompt, principal) -> the reply's text
ModelCall = Callable[[str, str, str, Any], str]

_GATE = threading.BoundedSemaphore(MAX_CONCURRENT)
_LIVE_LOCK = threading.Lock()
_LIVE: dict[str, threading.Thread] = {}


class GenerationFailed(RuntimeError):
    """The generation stops with a reason the person reads (and, for a refused answer,
    the validation messages)."""

    def __init__(self, code: str, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.errors = list(errors or [])


def default_model_call(model_id: str, system: str, user: str, principal: Any) -> str:
    """One text answer from ``model_id``, built by the hub's single constructor: the
    model gateway the catalog names for it, with the hub's key for that provider; a model
    the caller may not use is refused there."""
    from strands import Agent as StrandsAgent

    from app.services import aws_clients
    from app.services.strands_eval.jobs_recommend import partial_text
    from app.services.strands_eval.model_calls import is_max_tokens_error

    model = aws_clients.build_chat_model(
        model_id, max_tokens=MAX_OUTPUT_TOKENS, temperature=TEMPERATURE,
        read_timeout_s=MODEL_READ_TIMEOUT_S, principal=principal,
    )
    agent = StrandsAgent(model=model, system_prompt=system, callback_handler=None)
    try:
        return str(agent(user)).strip()
    except Exception as exc:  # noqa: BLE001 — a cut answer is handed to the gate as it is
        if not is_max_tokens_error(exc):
            raise
        return partial_text(agent)


# The seam the tests (and nothing else) replace.
MODEL_CALL: ModelCall = default_model_call


def _now() -> datetime:
    return datetime.now(UTC)


def _event(event: str, **fields: Any) -> str:
    return json.dumps({"at": _now().isoformat(timespec="seconds"), "event": event, **fields},
                      ensure_ascii=False)


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------


def seed_rows(
    db: Session, workspace_id: str | None, agent_id: str, session_ids: list[str],
    reader: Any,
) -> list[ChatSession]:
    """The seed conversations, held to the Agent and to what an evaluation ``reader``
    starts may read (``session_visibility.evaluable_session_ids`` — the one rule every
    evaluation entrance asks: the reader's own conversations, everybody's for an
    administrator). An id that is not one of them is refused: a conversation is not
    probeable."""
    wanted = list(dict.fromkeys(session_ids))
    if not wanted:
        return []
    allowed = session_visibility.evaluable_session_ids(
        db, workspace_id, reader, wanted, agent_id=agent_id)
    query = db.query(ChatSession).filter(
        ChatSession.workspace_id == workspace_id, ChatSession.agent_id == agent_id,
        ChatSession.session_id.in_(allowed),
    )
    found = {row.session_id: row for row in query.all()} if allowed else {}
    missing = [s for s in wanted if s not in found]
    if missing:
        raise AppError("eval_plan.seed_session_not_found",
                       "a seed conversation is not one of your conversations with this Agent",
                       {"session_ids": missing}, status_code=404)
    return [found[s] for s in wanted]


def in_flight(db: Session, workspace_id: str | None, creator: creators.Creator) -> str | None:
    """The id of a generation this caller already has queued or running here."""
    query = db.query(EvalPlanSource.id).filter(
        EvalPlanSource.workspace_id == workspace_id, EvalPlanSource.status.in_(ACTIVE))
    query = query.filter(EvalPlanSource.created_by == creator.user_id
                         if creator.user_id is not None
                         else EvalPlanSource.created_by.is_(None))
    row = query.first()
    return row[0] if row else None


def start(
    db: Session, *, workspace_id: str | None, agent: Agent, creator: creators.Creator,
    should_do: str, must_not: str, language: str, seeds: list[ChatSession],
) -> EvalPlanSource:
    """Record one generation request (``queued``). The caller launches ``start_async``."""
    busy = in_flight(db, workspace_id, creator)
    if busy is not None:
        raise AppError("eval_plan.generation_in_progress",
                       "you already have an evaluation plan being generated in this "
                       "workspace — wait for it to finish",
                       {"source_id": busy}, status_code=409)
    ordinal = db.execute(
        select(func.count()).select_from(EvalPlanSource).where(
            EvalPlanSource.workspace_id == workspace_id, EvalPlanSource.agent_id == agent.id)
    ).scalar() or 0
    row = EvalPlanSource(
        workspace_id=workspace_id, agent_id=agent.id, agent_name=agent.name,
        agent_method=agent.method or "",
        requirements={"should_do": should_do.strip(), "must_not": must_not.strip(),
                      "language": prompts.language_of(language)},
        seed_sessions=[{"session_id": s.session_id, "turns": int(s.turns or 0)} for s in seeds],
        revision=int(ordinal) + 1, status="queued", stage="collect",
        log=_event("queued") + "\n",
    )
    creators.stamp(row, creator)
    db.add(row)
    db.commit()
    return row


def restart(db: Session, row: EvalPlanSource) -> EvalPlanSource:
    """Queue a FAILED generation again on the same row (same Agent, requirements and
    seeds). Anything else is refused: a ready source is immutable, a running one runs."""
    if row.status != "failed":
        raise AppError("eval_plan.generation_not_failed",
                       f"only a failed generation can be started again (status: {row.status})",
                       {"status": row.status}, status_code=409)
    creator = creators.Creator(user_id=row.created_by, name=row.created_by_name)
    busy = in_flight(db, row.workspace_id, creator)
    if busy is not None:
        raise AppError("eval_plan.generation_in_progress",
                       "you already have an evaluation plan being generated in this "
                       "workspace — wait for it to finish",
                       {"source_id": busy}, status_code=409)
    claimed = db.execute(
        update(EvalPlanSource)
        .where(EvalPlanSource.id == row.id, EvalPlanSource.status == "failed")
        .values(status="queued", stage="collect", attempts=0, error=None, error_detail=None,
                worker_token=None, log=(row.log or "") + _event("queued", retry=True) + "\n")
    ).rowcount
    db.commit()
    db.refresh(row)
    if claimed != 1:
        raise AppError("eval_plan.generation_not_failed",
                       "the generation was started again by another request",
                       {"status": row.status}, status_code=409)
    return row


# ---------------------------------------------------------------------------
# the task
# ---------------------------------------------------------------------------


class _Lost(RuntimeError):
    """Another task owns the row (or it is gone): write nothing."""


class _Task:
    def __init__(self, source_id: str, token: str, model_call: ModelCall) -> None:
        self.source_id = source_id
        self.token = token
        self.model_call = model_call

    def _save(self, db: Session, event: str, **fields: Any) -> None:
        row = db.get(EvalPlanSource, self.source_id)
        if row is None:
            raise _Lost(self.source_id)
        logged = {k: v for k, v in fields.items() if k in ("stage", "status", "attempts", "error")}
        saved = db.execute(
            update(EvalPlanSource)
            .where(EvalPlanSource.id == self.source_id,
                   EvalPlanSource.worker_token == self.token)
            .values(log=(row.log or "") + _event(event, **logged) + "\n", **fields)
        ).rowcount
        db.commit()
        db.expire_all()
        if saved != 1:
            raise _Lost(self.source_id)

    def _seeds(self, db: Session, row: EvalPlanSource, reader: Reader,
               ) -> tuple[list[dict[str, Any]], list[str]]:
        """``(seeds, notes)``: the text of the seed conversations the CREATOR may read now.
        One that is another person's by now (the creator was an administrator when it was
        picked and is not any more) is left out and noted — never read."""
        picked = [str(seed.get("session_id") or "")
                  for seed in (row.seed_sessions or [])[:MAX_SEED_SESSIONS]]
        # the same rule the request applied (`seed_rows`), asked again of the creator now
        readable = set(session_visibility.evaluable_session_ids(
            db, row.workspace_id, reader.snapshot(), picked))
        out, notes = [], []
        for index, session_id in enumerate(picked):
            if session_id not in readable:
                notes.append(f"seed conversation {index + 1} is not one the creator may read "
                             "any more — not used")
                continue
            messages = (
                db.query(ChatMessage)
                .filter(ChatMessage.workspace_id == row.workspace_id,
                        ChatMessage.agent_id == row.agent_id,
                        ChatMessage.session_id == session_id,
                        ChatMessage.role.in_(("user", "agent", "tool")))
                .order_by(ChatMessage.id.asc()).limit(MAX_SEED_TURNS).all()
            )
            turns = [{"role": m.role, "text": m.text or "", "name": m.name} for m in messages]
            if any(t["role"] == "user" for t in turns):
                out.append({"label": f"Conversation {index + 1}", "turns": turns})
        return out, notes

    def run(self) -> None:
        db = SessionLocal()
        try:
            self._run(db)
        except _Lost:
            logger.info("evaluation plan %s: another task owns the row", self.source_id)
        except GenerationFailed as exc:
            self._fail(db, str(exc), {"code": exc.code, "errors": exc.errors})
        except AppError as exc:
            self._fail(db, exc.message, {"code": exc.code, "errors": []})
        except Exception as exc:  # noqa: BLE001 — recorded on the row for the person
            logger.exception("evaluation plan %s: generation crashed", self.source_id)
            self._fail(db, clip(f"{type(exc).__name__}: {exc}", 500),
                       {"code": "eval_plan.generation_error", "errors": []})
        finally:
            db.close()

    def _fail(self, db: Session, message: str, detail: dict[str, Any]) -> None:
        db.rollback()
        try:
            # masked before the cut, so a secret is never left in half at the limit
            self._save(db, "failed", status="failed", error=clip(message, 2000),
                       error_detail=detail, worker_token=None)
        except _Lost:
            pass

    def _run(self, db: Session) -> None:
        self._save(db, "collect", status="generating", stage="collect")
        row = db.get(EvalPlanSource, self.source_id)
        agent = db.get(Agent, row.agent_id)
        if agent is None or agent.workspace_id != row.workspace_id or agent.status == "deleted":
            raise GenerationFailed("eval_plan.agent_gone",
                                   "the Agent was deleted before the plan could be generated")
        spec = dict(agent.spec or {})
        catalog = tool_catalog.snapshot(spec)
        tools = tool_catalog.tools_of(catalog)
        facts = source_contract.agent_facts(agent.name, spec)
        reader = creator_now(db, row)
        seeds, seed_notes = self._seeds(db, row, reader)
        requirements = row.requirements or {}
        system = prompts.system_prompt(requirements.get("language"))
        first = prompts.user_prompt(
            agent_name=agent.name, spec=spec, tools=tools,
            should_do=str(requirements.get("should_do") or ""),
            must_not=str(requirements.get("must_not") or ""), seeds=seeds,
        )
        from app.schemas.agent import agent_default_model_id

        model_id = agent_default_model_id()
        principal = model_catalog.Principal(reader.user_id, reader.is_admin)
        self._save(db, "collected", catalog=catalog, model_id=model_id)

        prompt, errors, answer = first, [], ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._save(db, "generate", stage="generate", attempts=attempt)
            answer = self.model_call(model_id, system, prompt, principal)
            self._save(db, "validate", stage="validate")
            content, notes, errors = self._check(answer, facts, tools, catalog, bool(seeds))
            notes = seed_notes + notes
            if not errors:
                break
            logger.info("evaluation plan %s: answer %d refused (%d error(s))",
                        self.source_id, attempt, len(errors))
            prompt = prompts.retry_prompt(first, answer, errors)
        else:
            raise GenerationFailed(
                "eval_plan.generation_invalid",
                f"the model's answer did not pass the plan checks after {MAX_ATTEMPTS} "
                "attempts — start the generation again, or say more about what the Agent "
                "must do", errors)

        self._save(db, "draft", stage="draft", content=content,
                   content_hash=source_contract.canonical_hash(content),
                   error_detail={"code": None, "errors": [], "notes": notes} if notes else None)
        row = db.get(EvalPlanSource, self.source_id)
        assets.prepare_plan(db, row, created_by=row.created_by_name or "", drafting=True)
        self._save(db, "ready", status="ready", worker_token=None)

    @staticmethod
    def _check(
        answer: str, facts: dict[str, Any], tools: Any, catalog: dict[str, Any], seeded: bool,
    ) -> tuple[dict[str, Any], list[str], list[str]]:
        data, problem = prompts.extract_json(answer)
        if data is None:
            return {}, [], [str(problem)]
        content, notes, errors = prompts.normalise(data, facts, tools, seeded=seeded)
        if errors:
            return {}, notes, errors
        valid, display, errors = source_contract.validate(content, catalog)
        return (source_contract.content_dump(valid) if valid else display), notes, errors


@dataclass(frozen=True)
class Reader:
    """The creator of a source as the ledger has the account now: what the task may read
    and which models it may use are this person's, not the task's."""

    user_id: str | None
    human_actor: str
    is_admin: bool

    def snapshot(self) -> dict[str, Any]:
        """As ``session_visibility`` takes a reader."""
        return {"user_id": self.user_id, "human_actor": self.human_actor,
                "admin": self.is_admin}


def creator_now(db: Session, row: EvalPlanSource) -> Reader:
    """The creator's CURRENT account, by the one rule for work that outlives its request
    (``session_visibility.reader_of_creator``): a row without a creator is the built-in
    administrator's / the auth-disabled operator's (an administrator). A creator whose
    account is gone, disabled or expired stops the generation: nobody is left to read for."""
    now = session_visibility.reader_of_creator(db, row.created_by)
    if not session_visibility.reader_is_active(now):
        raise GenerationFailed(
            "eval_plan.creator_inactive",
            "the account that started this generation is no longer active — nothing was read "
            "or generated on its behalf")
    if row.created_by is None:
        return Reader(None, row.created_by_name or "", True)
    return Reader(now["user_id"], now["human_actor"], session_visibility.reader_is_admin(now))


def run(source_id: str, model_call: ModelCall | None = None) -> bool:
    """Run one queued generation to its end, synchronously. False when the row is not
    queued (already claimed, finished or gone)."""
    token = secrets.token_hex(16)
    db = SessionLocal()
    try:
        claimed = db.execute(
            update(EvalPlanSource)
            .where(EvalPlanSource.id == source_id, EvalPlanSource.status == "queued",
                   EvalPlanSource.worker_token.is_(None))
            .values(worker_token=token)
        ).rowcount
        db.commit()
    finally:
        db.close()
    if claimed != 1:
        return False
    with _GATE:
        _Task(source_id, token, model_call or MODEL_CALL).run()
    return True


def start_async(source_id: str) -> threading.Thread | None:
    with _LIVE_LOCK:
        current = _LIVE.get(source_id)
        if current is not None and current.is_alive():
            return None
        thread = threading.Thread(target=run, args=(source_id,),
                                  name=f"eval-plan-{source_id[:8]}", daemon=True)
        _LIVE[source_id] = thread
        thread.start()
        return thread


def sweep_interrupted() -> list[str]:
    """Startup: a generation a restart cut short is failed with the reason; nothing was
    created, so the person simply starts it again."""
    db = SessionLocal()
    try:
        rows = db.query(EvalPlanSource).filter(EvalPlanSource.status.in_(ACTIVE)).all()
        swept = []
        for row in rows:
            row.status = "failed"
            row.error = INTERRUPTED
            row.error_detail = {"code": "eval_plan.generation_interrupted", "errors": []}
            row.worker_token = None
            row.log = (row.log or "") + _event("failed", status="failed", error=INTERRUPTED) + "\n"
            swept.append(row.id)
        if swept:
            db.commit()
        return swept
    finally:
        db.close()
