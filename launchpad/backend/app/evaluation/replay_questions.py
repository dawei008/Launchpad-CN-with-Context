"""Whose questions a replay sends.

A replay is sent as the person who STARTS it: the tested agent calls the tools that person
may call and reads the data that person may read. The questions, though, are the dataset's —
and a dataset is shared: somebody else may have written them, or changed them since the
caller last looked. A member can write a dataset, wait for an administrator to press
"evaluate again", and have the agent act with the administrator's rights on the member's
words. Withholding what the replay said from the member (users-and-ownership §7.3) closes the
reading half of that; a tool call with a side effect has happened before anybody reads
anything.

So the person who starts a replay of questions they did not write says so explicitly, in the
request, for exactly the content that will be sent:

* ``of`` tells whose the questions are (``author_name``; ``known`` is False when the items
  were last changed by a writer that left no name), whether they are the caller's own
  (``mine`` — items no ``users`` row wrote are an administrator's, like every row without
  a creator), and whether the caller must confirm them (``needs_confirmation``): not their
  own, and the caller has not already started a run on exactly this content
  (``fingerprint``: ``scenarios.items_fingerprint`` of what will be replayed — the same
  value a run records, so an edit of any item changes it);
* ``require_confirmed`` refuses with 409 ``evaluation.replay_questions_unconfirmed`` unless
  the request carries that fingerprint back (``confirm_questions``). A console notice alone
  is not the control: every entrance that starts a replay of a dataset asks here — a run, a
  rerun, a canary's traffic.

The confirmation names the content, not the dataset: if the owner changes it between the
moment the caller read the notice and the moment they start, the fingerprint differs and the
request is refused again with the new one.

**Who wrote the items is recorded only when it is known for ALL of them.**
Where it is not, the items are "of an unknown writer" and EVERYBODY confirms
them, an administrator too — never "an administrator's own":

* a write by somebody who is not the writer of the items as they were, and that keeps any
  of them (an append, an edit of one row, a rebinding to another agent), leaves the dataset
  with more than one writer: unknown (``write_items``). Replacing every item makes them the
  replacer's;
* items read from conversations are the writer's only when that person opened every one of
  those conversations (``write_items(..., authored=False)`` otherwise — an administrator
  who gathers other people's conversations did not write what was said in them);
* a cloud copy is its ledger row's writer's only while the row exists AND still holds
  exactly the content to be replayed (``cloud_row``): a copy whose row was deleted, an
  older published version, a draft the row has moved on from — unknown.

The one "no ``users`` row" case that stays an administrator's is a row that exists, was
never written again and has no creator (the built-in administrator's, a row older than the
column), as everywhere else in the ledger.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.evaluation.models import EvalDataset, EvalRun
from app.evaluation.scenarios import items_fingerprint, normalize_scenarios, scenario_prompts

CODE = "evaluation.replay_questions_unconfirmed"


@dataclass(frozen=True)
class Questions:
    """What one replay would send, and whose words they are."""

    dataset_id: str
    fingerprint: str
    count: int
    author_name: str | None
    known: bool
    mine: bool
    needs_confirmation: bool

    def view(self) -> dict[str, Any]:
        """The additive ``questions`` block of the pre-start notice and of the refusal."""
        return {"dataset_id": self.dataset_id, "fingerprint": self.fingerprint,
                "count": self.count, "author": self.author_name, "author_known": self.known,
                "mine": self.mine, "needs_confirmation": self.needs_confirmation}


def _names_somebody(writer: Any | None) -> bool:
    return writer is not None and bool(
        getattr(writer, "user_id", None) or getattr(writer, "name", None))


def stamp(dataset: EvalDataset, writer: Any | None) -> None:
    """``writer`` (a ``creators.Creator``) wrote ALL of ``dataset``'s items as they are now.
    Call right after assigning ``items`` (the assignment moved ``revision`` on). A writer
    that names nobody marks the items as of an unknown writer (``mark_unknown``)."""
    if not _names_somebody(writer):
        mark_unknown(dataset)
        return
    dataset.changed_by = getattr(writer, "user_id", None)
    dataset.changed_by_name = getattr(writer, "name", None)
    dataset.changed_revision = dataset.revision or 1


def mark_unknown(dataset: EvalDataset) -> None:
    """Nobody in particular wrote ``dataset``'s items as they are now — more than one
    person did, or they were gathered from somebody else's words. A stamp of the current
    revision that names nobody: everybody confirms them (``author``)."""
    dataset.changed_by = None
    dataset.changed_by_name = None
    dataset.changed_revision = dataset.revision or 1


def _sent_in_order(items: list[dict[str, Any]] | None) -> list[str]:
    """One key per item, in item order, for what a replay of it SENDS — the prompts of its
    turns, a simulated persona's profile and opening input — whatever its id, split,
    metadata or ground truth. Two items with the same key say the same thing to the agent."""
    return [json.dumps([scenario_prompts(scenario), scenario.get("actor_profile"),
                        scenario.get("input")], sort_keys=True, ensure_ascii=False,
                       default=str)
            for scenario in normalize_scenarios(list(items or []))]


def _sent(items: list[dict[str, Any]] | None) -> set[str]:
    return set(_sent_in_order(items))


def rewrite_items(dataset: EvalDataset, items: list[dict[str, Any]]) -> None:
    """Assign ``items`` for a rewrite the PLATFORM makes that changes nothing a replay
    sends (an id resolved into an item's metadata): the items stay whose they were. Used
    for anything else — other words, another order, a writer that was not known — it
    leaves them of an unknown writer."""
    was_id, was_name, was_known = author(dataset)
    unchanged = _sent_in_order(dataset.items) == _sent_in_order(items)
    dataset.items = items
    if was_known and unchanged and (was_id or was_name):
        dataset.changed_by, dataset.changed_by_name = was_id, was_name
        dataset.changed_revision = dataset.revision or 1
    else:
        mark_unknown(dataset)


def write_items(dataset: EvalDataset, items: list[dict[str, Any]], writer: Any | None, *,
                authored: bool = True) -> None:
    """Assign ``items`` to ``dataset`` and record whose they are now — THE way a ledger
    row's items are replaced or appended to (a new row is its creator's, or
    ``mark_unknown`` when its items were gathered from other people's words).

    ``writer`` wrote all of them only when the writer wrote what they submitted
    (``authored`` — False for items read from conversations that person did not open) and
    either was already the writer of the items as they were, or kept none of those: an
    item that stays is still its earlier writer's, so anything else leaves the dataset
    with more than one writer — of an unknown writer, for everybody."""
    was_id, was_name, was_known = author(dataset)
    kept = _sent(dataset.items) & _sent(items)
    dataset.items = items
    if not authored or not _names_somebody(writer):
        mark_unknown(dataset)
        return
    writer_id, writer_name = getattr(writer, "user_id", None), getattr(writer, "name", None)
    same = was_known and (was_id == writer_id if (was_id or writer_id)
                          else was_name is not None and was_name == writer_name)
    if same or not kept:
        stamp(dataset, writer)
    else:
        mark_unknown(dataset)


def author(dataset: EvalDataset | None) -> tuple[str | None, str | None, bool]:
    """``(users.id, name, known)`` of who wrote ``dataset``'s items as they are now."""
    if dataset is None:
        # no ledger row vouches for them: a cloud copy whose row was deleted (the copy
        # stays, listed for everybody), an older version, a dataset made outside the
        # console. Whoever wrote them, nothing here says it was the caller — unknown, never
        # "an administrator's"
        return None, None, False
    revision = dataset.revision or 1
    if dataset.changed_revision == revision:
        if dataset.changed_by is None and dataset.changed_by_name is None:
            return None, None, False  # ``mark_unknown``: more than one writer, or gathered
        return dataset.changed_by, dataset.changed_by_name, True
    if revision == 1:
        return dataset.created_by, dataset.created_by_name, True
    # the items were replaced since the last stamp by a writer that named nobody
    return None, None, False


def _same_person(user_id: str | None, name: str | None, identity: Any) -> bool:
    """Whether the writer ``(user_id, name)`` is the caller. A writer without a ``users``
    row — the built-in administrator, the local operator, a system path, a row older than
    the column — is "an administrator" as everywhere else in the ledger (``ownership``: a
    NULL creator is an administrator's): such items are an administrator's own and
    somebody else's to a member."""
    if user_id is not None:
        return user_id == getattr(identity, "user_id", None)
    return getattr(identity, "role", None) == "admin"


def _already_started(db: Session, workspace_id: str, dataset_id: str, fingerprint: str,
                     identity: Any) -> bool:
    """Whether the caller already started a run that replayed exactly this content."""
    query = db.query(EvalRun.id).filter(
        EvalRun.workspace_id == workspace_id, EvalRun.dataset_id == dataset_id,
        EvalRun.dataset_fingerprint == fingerprint)
    caller_id = getattr(identity, "user_id", None)
    if caller_id is not None:
        query = query.filter(EvalRun.created_by == caller_id)
    else:
        query = query.filter(EvalRun.created_by.is_(None),
                             EvalRun.created_by_name == getattr(identity, "username", None))
    return query.first() is not None


def cloud_row(db: Session, workspace_id: str, cloud_dataset_id: str,
              items: list[dict[str, Any]]) -> EvalDataset | None:
    """The ledger row that vouches for ``items`` read from a cloud dataset (its draft or a
    published version, the WHOLE of it, before a split is taken): a row synced to that
    cloud id that holds exactly this content now — its writer wrote what will be replayed.
    ``None`` (the items are then of an unknown writer, ``author``) when there is no such
    row: it was deleted, the content is an older version or a draft the row has moved on
    from, or two rows that hold it name different writers."""
    wanted = items_fingerprint(items)
    if wanted is None:
        return None
    found: EvalDataset | None = None
    for row in db.query(EvalDataset).filter(EvalDataset.workspace_id == workspace_id).all():
        if str((row.cloud or {}).get("dataset_id") or "") != cloud_dataset_id:
            continue
        if items_fingerprint(list(row.items or [])) != wanted:
            continue
        if found is not None and author(found) != author(row):
            return None
        found = found or row
    return found


def of(db: Session, workspace_id: str, identity: Any, *, dataset_id: str,
       dataset: EvalDataset | None, items: list[dict[str, Any]],
       remember_runs: bool = True) -> Questions | None:
    """The questions a replay of ``items`` would send; ``None`` when there are none.
    ``dataset`` is the ledger row that holds them (for a cloud dataset: ``cloud_row``) —
    ``None`` when no row vouches for them (they are then of an unknown writer and
    everybody confirms them, see ``author``)."""
    fingerprint = items_fingerprint(items)
    if fingerprint is None:
        return None
    user_id, name, known = author(dataset)
    mine = known and _same_person(user_id, name, identity)
    needs = not mine and not (remember_runs and _already_started(
        db, workspace_id, dataset_id, fingerprint[0], identity))
    return Questions(dataset_id=dataset_id, fingerprint=fingerprint[0], count=fingerprint[1],
                     author_name=name, known=known, mine=mine, needs_confirmation=needs)


def require_confirmed(questions: Questions | None, confirmed: str | None) -> None:
    """Refuse a replay of questions the caller did not write and did not confirm."""
    if questions is None or not questions.needs_confirmation:
        return
    if confirmed is not None and confirmed == questions.fingerprint:
        return
    who = questions.author_name if questions.known and questions.author_name else None
    raise AppError(
        CODE,
        (f"these {questions.count} question(s) were written by {who}" if who else
         f"these {questions.count} question(s) were not written by you")
        + " and will be sent as YOU: the agent calls the tools you may call and reads the "
          "data you may read. Read them, then start again with confirm_questions set to "
          "the fingerprint given here",
        {"questions": questions.view()},
        status_code=409,
    )
