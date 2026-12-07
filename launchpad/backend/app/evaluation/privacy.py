"""What a reader is shown of an evaluation that judged somebody else's conversation.

A judge's explanation, an extraction excerpt, an insight's description or a recommended
prompt is written FROM a conversation and quotes or paraphrases it. The content of a
conversation is its opener's and an administrator's (``services/session_visibility.py``),
so what was derived from it is too: a member reads the scores of
a run or an online configuration that covered other members' conversations — the per-evaluator
aggregates, the counts, the labels — and none of the text about those conversations. An
administrator reads everything; so does the member whose conversation it is.

A member can only START an evaluation over their own conversations
(``service.plan_run``), so this matters for what an administrator started and for a
runtime canary's arms.

A REPLAY is read the same way: it acts as the person who
started it, so what the tested agent answered — and what a judge wrote about it — holds what
that person may see. A run's replayed scenarios, a canary's traffic and an optimiser's
rollouts are their initiator's and an administrator's to read; another member keeps the
scores, the labels and the counts. A recommendation an optimiser wrote from its rollouts is
read by whoever started that optimisation (``Reader.owners``).

One ``Reader`` per request (``require_reader``): the sessions of the workspace that are
somebody else's — the conversations the caller did not open and the sessions of the replays
the caller did not start: the same denylist the observability pages use
(``session_visibility.others_session_ids``), so a session the caller may read there (their
own conversation, their own replay) keeps its text here. A session no ledger row gives
anybody is read there by the creator of the agent that served it, while that agent lives,
and by an administrator (``services/observability_access.py``) — and so is what a judge
wrote about it: a route that knows which agent an evaluation is on asks ``Reader.on``. The
functions below return a redacted COPY and mark what they withheld with
``withheld: "other_members_conversation"`` so the console can say why a field is empty.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any, ClassVar

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import AppError
from app.models.ledger import Agent
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import replay_sessions, session_visibility

WITHHELD = "other_members_conversation"
INSIGHT_TREES = ("failures", "userIntents", "executionSummaries")
# what a per-session insight member says about its session
_MEMBER_TEXT = ("userMessages", "approachTaken", "finalOutcome")
# what a recommendation's `result` may keep when its text is withheld
_RESULT_FACTS = ("provider", "provider_model_id", "scope", "excluded_sessions",
                 "held_out_sessions", "held_out_excluded")


class _AllBut(frozenset[str]):
    """"Somebody else's" for a reader who does not own the agent an evaluation is on:
    every session but the reader's own — the conversations other people opened AND the
    calls the ledger gives nobody."""

    mine: frozenset[str]

    def __new__(cls, mine: Iterable[str]) -> _AllBut:
        self = super().__new__(cls)
        self.mine = frozenset(mine)
        return self

    def __contains__(self, session_id: object) -> bool:
        return session_id not in self.mine

    def __bool__(self) -> bool:
        return True


@dataclass(frozen=True)
class Reader:
    """Whose judged text a request may read: everything but ``others`` — the sessions that
    are somebody else's — and the products of the replays in ``owners`` (``(owner kind,
    owner id)`` of every replay somebody else started). ``mine`` (None for an
    administrator): the sessions the ledger gives the reader; ``agents``: the living
    agents the reader created — what ``on`` needs."""

    others: frozenset[str]
    owners: frozenset[tuple[str, str]] = frozenset()
    mine: frozenset[str] | None = None
    agents: frozenset[str] = frozenset()

    ALL: ClassVar[Reader]

    def on(self, agent_id: Any) -> Reader:
        """This reader for an evaluation on ``agent_id``: the text about a call the ledger
        gives nobody is read by the agent's creator while the agent lives — anybody else
        (but an administrator) reads the text about their own sessions only."""
        if self.mine is None or (agent_id and str(agent_id) in self.agents):
            return self
        return replace(self, others=_AllBut(self.mine))

    def hides(self, session_id: Any) -> bool:
        return bool(session_id) and str(session_id) in self.others

    def hides_any(self, session_ids: Iterable[Any]) -> bool:
        return bool(self.others) and any(self.hides(sid) for sid in session_ids)

    def hides_replay(self, owner_kind: str, owner_id: Any) -> bool:
        """Whether a whole replay (an optimiser's job, by its recommendation row) is one
        somebody else started."""
        return bool(owner_id) and (owner_kind, str(owner_id)) in self.owners


Reader.ALL = Reader(others=frozenset())


def require_reader(
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> Reader:
    """FastAPI dependency: the caller's ``Reader`` in the request's workspace — empty,
    without a query, for an administrator; computed once per request."""
    cached = getattr(request.state, "evaluation_reader", None)
    if isinstance(cached, Reader):
        return cached
    snapshot = session_visibility.reader_of_request(request)
    owners: frozenset[tuple[str, str]] = frozenset()
    mine: frozenset[str] | None = None
    agents: frozenset[str] = frozenset()
    if not session_visibility.reader_is_admin(snapshot):
        user_id = snapshot.get("user_id")
        owners = replay_sessions.others_owners(db, ws.id, user_id)
        mine = session_visibility.evaluable_universe(db, ws.id, snapshot)
        agents = frozenset(agent_id for (agent_id,) in db.query(Agent.id).filter(
            Agent.workspace_id == ws.id, Agent.status != "deleted",
            Agent.created_by.is_not(None), Agent.created_by == user_id)) if user_id else agents
    reader = Reader(others=session_visibility.others_of_reader(db, ws.id, snapshot),
                    owners=owners, mine=mine, agents=agents)
    request.state.evaluation_reader = reader
    return reader


# ── per-session judge records ────────────────────────────────────────────────────────


def _result_row(row: dict[str, Any]) -> dict[str, Any]:
    """One judge record without what the judge wrote: the score and the label stay."""
    return {**row, "explanation": None, "error_message": None, "withheld": WITHHELD}


def _extraction(check: Any) -> Any:
    """A session's extraction reconciliation without the answer excerpts."""
    if not isinstance(check, dict) or not check.get("mismatches"):
        return check
    return {**check, "mismatches": [
        {**m, "expected_head": None, "extracted_head": None} for m in check["mismatches"]
        if isinstance(m, dict)]}


def run_results(payload: dict[str, Any], reader: Reader) -> dict[str, Any]:
    """``service.run_results`` for ``reader``: the sessions other members opened keep
    their scores and labels and lose the explanations and excerpts."""
    if not reader.others or not payload.get("sessions"):
        return payload
    sessions = []
    for entry in payload["sessions"]:
        if not reader.hides(entry.get("session_id")):
            sessions.append(entry)
            continue
        sessions.append({
            **entry,
            "results": [_result_row(row) for row in entry.get("results") or []],
            "extraction_check": _extraction(entry.get("extraction_check")),
            "withheld": WITHHELD,
        })
    return {**payload, "sessions": sessions}


def online_results(payload: dict[str, Any], reader: Reader) -> dict[str, Any]:
    """``online.results`` for ``reader``: the recent rows of other members' conversations
    keep their scores and lose the judge's text."""
    if not reader.others or not payload.get("recent"):
        return payload
    recent = [
        {**row, "explanation": None, "error": None, "withheld": WITHHELD}
        if reader.hides(row.get("session_id")) else row
        for row in payload["recent"]
    ]
    return {**payload, "recent": recent}


# ── insights ─────────────────────────────────────────────────────────────────────────


def _cluster(cluster: dict[str, Any], hidden: Any) -> dict[str, Any]:
    members = cluster.get("affectedSessions")
    if not isinstance(members, list) or not any(
            isinstance(m, dict) and hidden(m.get("sessionId")) for m in members):
        return cluster
    kept = []
    for member in members:
        if isinstance(member, dict) and hidden(member.get("sessionId")):
            kept.append({**{k: v for k, v in member.items() if k not in _MEMBER_TEXT},
                         "withheld": WITHHELD})
        else:
            kept.append(member)
    out = {**cluster, "affectedSessions": kept, "description": None, "withheld": WITHHELD}
    # a cluster's description, root causes and fixes are written from its sessions without
    # saying which: with one of them somebody else's, none of that text is shown
    if "subCategories" in out:
        out["subCategories"] = []
    if "fix_recommendation" in out:
        out["fix_recommendation"] = None
    return out


def insights(blob: Any, hidden: Any) -> Any:
    """An insights report (``EvalRun.insights``) without the text of the clusters that
    include a session ``hidden(session_id)`` is true for: the cluster's name, its count and
    its percentage stay — the aggregate — and its description, root causes, fixes and the
    hidden sessions' own lines go."""
    if not isinstance(blob, dict):
        return blob
    out = dict(blob)
    for tree in INSIGHT_TREES:
        clusters = blob.get(tree)
        if isinstance(clusters, list):
            out[tree] = [_cluster(c, hidden) if isinstance(c, dict) else c for c in clusters]
    return out


def run_insights(blob: Any, reader: Reader) -> Any:
    return insights(blob, reader.hides) if reader.others else blob


# ── recommendations ──────────────────────────────────────────────────────────────────


def evidence_sessions(run: Any, row: Any) -> list[str]:
    """The sessions a recommendation was written from: its run's, minus what its own scope
    and the adversarial / held-out rules left out."""
    result = row.result if isinstance(row.result, dict) else {}
    left_out = {str(s) for s in (result.get("scope") or {}).get("left_out") or []}
    for key in ("excluded_sessions", "held_out_sessions"):
        left_out |= {str(e.get("session_id")) for e in result.get(key) or []
                     if isinstance(e, dict)}
    return [str(s) for s in (run.session_ids or []) if str(s) not in left_out]


def recommendation_withheld(run: Any, row: Any, reader: Reader) -> bool:
    """Written from sessions that are somebody else's — or by an optimiser somebody else
    started: its rollouts ran with that person's rights, and the prompt it recommends was
    reflected from what they returned."""
    reader = reader.on(getattr(run, "agent_id", None))
    return (reader.hides_any(evidence_sessions(run, row))
            or reader.hides_replay(replay_sessions.OWNER_OPTIMIZE, getattr(row, "id", None)))


def recommendation(out: dict[str, Any], run: Any, row: Any, reader: Reader) -> dict[str, Any]:
    """``recommendations.out`` for ``reader``: a recommendation written from another
    member's conversations keeps its status and loses the text it produced."""
    if not recommendation_withheld(run, row, reader):
        return out
    result = out.get("result")
    result = result if isinstance(result, dict) else {}
    return {
        **out,
        "result": {k: v for k, v in result.items() if k in _RESULT_FACTS},
        "final_prompt": None,
        "withheld": WITHHELD,
    }


def require_recommendation_readable(run: Any, row: Any, reader: Reader, action: str) -> None:
    """Accepting or revising publishes the recommended text into the agent: refused for a
    reader the text is withheld from."""
    if recommendation_withheld(run, row, reader):
        raise AppError(
            "recommendation.withheld",
            f"this recommendation was written from other members' conversations or by an "
            f"optimisation somebody else started — only they or an administrator may "
            f"{action} it",
            {"action": action, "withheld": WITHHELD}, status_code=403,
        )
