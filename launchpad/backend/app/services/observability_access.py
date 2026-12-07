"""Who reads a call of an agent — the telemetry of 运行监控 and everything gathered from it.

The AWS sources are account-wide. A caller-supplied agent id is a transcript hint,
never evidence that an arbitrary session belongs to that agent.

ONE rule decides every reading (`CallRule.reads`, users-and-ownership §7.5):

* the call must be this environment's: the service that recorded it is an agent this
  workspace's ledger records (a deleted one included), and one the caller may see
  (workspace isolation);
* a call the ledger gives somebody — a conversation, the runtime sessions derived from it,
  the sessions its A2A peers ran in, a replay — is read by that person and an
  administrator (`services/session_visibility.py` says whose it is). A conversation's row
  gives its opener the calls made under that id FROM the conversation on: what the id
  recorded before somebody opened a conversation under it is not theirs for holding the
  id (`CLAIM_SLACK_SECONDS`);
* a call the ledger gives NOBODY — an external caller's session, a request that carries no
  session at all (a read of the agent's card, a health check) — is read by the creator of
  the agent that served it and an administrator; once that agent is deleted, by an
  administrator only. The shape of the id decides nothing, and a deleted agent's row
  does not count as one every member sees.

The lists, the dashboard computed from them, every by-id read, the documents a content
reader is handed (`records_guard`) and both entrances that turn sessions into a dataset ask
it, so what a list does not carry an id does not open and no figure counts.
"""

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import NotFoundError
from app.models.ledger import Agent, ChatSession, ReplaySession
from app.models.policy import PolicyRuntimeSession
from app.services import agent_access, observability, runtime_sessions, visibility
from app.services.visibility import Viewer
from app.services.workspace import WorkspaceContext

# How much earlier than a conversation's ledger row its first call may be stamped: the row
# is written before the turn is sent, so only the difference between the hub's clock and
# the telemetry's is allowed for.
CLAIM_SLACK_SECONDS = 60.0


@dataclass(frozen=True)
class CallRule:
    """The rule, frozen for one caller: plain sets, no ledger session — a reader that fans
    out to other threads, or a background run, keeps it."""

    everything: bool             # the open console: nothing is asked
    admin: bool                  # an administrator: provenance only
    visible: frozenset[str]      # service names of this environment's agents the caller may see
    owned: frozenset[str]        # … whose every agent is alive and the caller's own
    ledger: frozenset[str]       # the sessions the ledger gives somebody
    replayed: Mapping[str, bool]  # a replay's session → whether it is the caller's to read
    denied: frozenset[str]       # somebody else's (`session_visibility.OthersSessions`)
    own: frozenset[str]          # the caller's own beyond the ledger's rows (A2A peers)
    # a conversation's id → when its ledger row was written (epoch seconds)
    opened: Mapping[str, float] = field(default_factory=dict)

    def service(self, name: Any) -> bool:
        """The service is an agent of this environment the caller may see."""
        return isinstance(name, str) and name.split(".", 1)[0] in self.visible

    def owns(self, name: Any) -> bool:
        """… and its calls that are nobody's are the caller's: the agent's creator while
        the agent lives, an administrator always."""
        if self.admin:
            return self.service(name)
        return isinstance(name, str) and name.split(".", 1)[0] in self.owned

    def withheld(self, session_id: Any) -> bool:
        """The ledger gives the session to somebody else."""
        return bool(session_id) and (
            session_id in self.denied or self.replayed.get(session_id) is False)

    def known(self, session_id: Any) -> bool:
        if not session_id:
            return False
        if session_id in self.replayed:
            return self.replayed[session_id]
        return session_id in self.ledger

    def given(self, session_id: Any, at: float | None = None) -> bool:
        """The ledger gives the caller the call made under `session_id` at `at` (epoch
        seconds; None: no time is known): the session is theirs, and the call is not
        older than the conversation the id names."""
        if not session_id or self.withheld(session_id):
            return False
        if not (self.known(session_id) or session_id in self.own):
            return False
        opened = self.opened.get(session_id)
        return at is None or opened is None or at >= opened - CLAIM_SLACK_SECONDS

    def reads(self, service: Any, session_id: Any = None, at: float | None = None) -> bool:
        """May the caller read a call `service` recorded under `session_id` (None: the
        call carries no session) at `at`?"""
        if self.everything:
            return True
        if not self.service(service) or self.withheld(session_id):
            return False
        return self.admin or self.given(session_id, at) or self.owns(service)

    def row(self, row: Mapping[str, Any]) -> bool:
        """A row of the session list or of a trace list."""
        if self.everything:
            return True
        # A latest(service) aggregate cannot prove every contributor is local.
        if float(row.get("service_count") or 0) > 1:
            return False
        session_id = row.get("session_id")
        # a row folded into its conversation carries the runtime sessions it absorbed:
        # none of them may be somebody else's (or a derived one nobody is recorded for)
        runtime = [*(row.get("runtime_session_ids") or []), row.get("runtime_session_id")]
        if any(self.withheld(sid) for sid in runtime if sid):
            return False
        if row.get("service"):
            return self.reads(row["service"], session_id,
                              seconds(row.get("first") or row.get("time")))
        return self.known(session_id) and not self.withheld(session_id)


def seconds(value: Any) -> float | None:
    """When a row, a trace or a telemetry document says its call was made, as epoch
    seconds: an ISO time, a datetime, or nanoseconds (a number or its digits). None for
    anything else — no time is no evidence."""
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value) / 1e9 if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        return float(value) / 1e9 if int(value) > 0 else None
    if isinstance(value, str) and value:
        try:
            return seconds(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


class TelemetryAccess:
    def __init__(self, db: Session, workspace: WorkspaceContext, viewer: Viewer, *, admin: bool,
                 denied_sessions: frozenset[str] = frozenset(), everything: bool = False,
                 own_sessions: frozenset[str] = frozenset()):
        """`admin`: an administrator — nobody's conversation is withheld from them, but the
        telemetry must still be THIS environment's (the spans log is the account's, and
        another environment's sessions are not this console's to list, count or open,
        whoever asks). `everything`: the open console (sign-in off, a local operator with
        the account's own credentials) — no rule at all. `denied_sessions`: the
        sessions the ledger gives somebody else (`session_visibility.hidden_session_ids`,
        with the sessions of the agents workspace isolation hides). `own_sessions`: sessions
        another ledger row than a conversation's gives THIS caller, said by the route that
        read that row (a replay without a recorded initiator names its sessions in the run)."""
        self.db, self.workspace, self.viewer, self.admin = db, workspace, viewer, admin
        self.denied_sessions = denied_sessions
        self.everything = everything
        self.own_sessions = own_sessions

    # ── the rule ────────────────────────────────────────────────────────────────────

    @cached_property
    def rule(self) -> CallRule:
        """`CallRule` for this caller, read from the ledger once per request."""
        if self.everything:
            return CallRule(everything=True, admin=self.admin, visible=frozenset(),
                            owned=frozenset(), ledger=frozenset(), replayed={},
                            denied=frozenset(), own=frozenset())
        visible = frozenset(
            name for name, agents in self.services.items()
            # an administrator: any agent of the workspace (deleted ones too); a member:
            # the agents they may see
            if self.admin or all(
                visibility.sees(self.viewer, self.db, agent.created_by) for agent in agents)
        )
        owned = visible if self.admin else frozenset(
            name for name in visible
            # a name two rows answer to (a deleted agent's name taken again) proves
            # nothing about which of them served the call: every one must be the caller's
            if all(agent.status != "deleted" and agent_access.is_creator(self.viewer, agent)
                   for agent in self.services[name])
        )
        return CallRule(
            everything=self.everything, admin=self.admin, visible=visible, owned=owned,
            ledger=frozenset(self.ledger_sessions), replayed=dict(self.replayed_sessions),
            denied=self.denied_sessions,
            own=frozenset(getattr(self.denied_sessions, "own_derived", ())) | self.own_sessions,
            opened=dict(self._opened),
        )

    def reads(self, service: Any, session_id: Any = None) -> bool:
        """THE question (`CallRule.reads`): may this caller read a call `service` recorded
        under `session_id`?"""
        return self.rule.reads(service, session_id)

    def records_guard(self, *, session_ids: frozenset[str] | None = None
                      ) -> Callable[[str, list[dict[str, Any]]], None] | None:
        """Freeze authorization before readers fan out; no DB/session is captured. Every
        document a content reader is about to use must be a call the caller may read."""
        if self.everything:
            return None
        rule = self.rule

        def guard(session_id: str, records: list[dict[str, Any]]) -> None:
            if rule.withheld(session_id) or (
                    session_ids is not None and session_id not in session_ids):
                raise NotFoundError("observability.session_not_found", "session not found")
            for record in records:
                if not isinstance(record, dict):
                    raise NotFoundError("observability.session_not_found", "session not found")
                resource = record.get("resource")
                resource = resource if isinstance(resource, dict) else {}
                attrs = resource.get("attributes")
                attrs = attrs if isinstance(attrs, dict) else resource
                service = _attribute(attrs, "service", "name")
                sessions = observability.record_session_ids(record)
                made = next((at for at in (seconds(record.get(key)) for key in (
                    "startTimeUnixNano", "timeUnixNano", "observedTimeUnixNano")) if at), None)
                if sessions != {session_id} or not rule.reads(service, session_id, made):
                    raise NotFoundError("observability.session_not_found", "session not found")

        return guard

    @cached_property
    def services(self) -> dict[str, list[Agent]]:
        """Exact SDK service bases only; display-name suffix matching is not authorization."""
        out = {}
        for agent in self.db.query(Agent).filter(Agent.workspace_id == self.workspace.id):
            if agent.resource_id:
                base = agent.resource_id.rsplit("-", 1)[0]
                for name in (base, f"harness_{base}", agent.resource_id):
                    out.setdefault(name, []).append(agent)
        return out

    def service(self, name: str | None) -> bool:
        """The service is this environment's and an agent the caller may see — provenance,
        not yet whose call it is (`reads`)."""
        return self.rule.service(name)

    @cached_property
    def _opened(self) -> dict[str, float]:
        """Every conversation id of the workspace → when its row was written (the latest,
        should two agents hold one id). One ledger query per request."""
        out: dict[str, float] = {}
        for sid, created_at in self.db.query(
                ChatSession.session_id, ChatSession.created_at).filter(
                ChatSession.workspace_id == self.workspace.id):
            at = seconds(created_at)
            if sid and at is not None:
                out[sid] = max(at, out.get(sid, at))
            elif sid:
                out.setdefault(sid, 0.0)
        return out

    @cached_property
    def ledger_sessions(self) -> set[str]:
        """The sessions the ledger gives SOMEBODY: the conversations, and the runtime
        sessions derived from a conversation that has its row. A derived-session record
        whose conversation has none names
        nobody: its conversation id is not "known" for whoever asks."""
        sessions = set(self._opened)
        rows = self.db.query(PolicyRuntimeSession.session_id,
                             PolicyRuntimeSession.runtime_session_id).join(
            Agent, Agent.id == PolicyRuntimeSession.agent_id).filter(
            Agent.workspace_id == self.workspace.id)
        sessions.update(runtime for conversation, runtime in rows
                        if runtime and conversation in sessions)
        return sessions

    def known_session(self, session_id: str | None) -> bool:
        return self.rule.known(session_id)

    @cached_property
    def replayed_sessions(self) -> dict[str, bool]:
        """Every session a replay of this workspace sent turns in → whether this caller may
        read it: its initiator or an administrator (`services/replay_sessions.py` — a
        replay is read like a conversation of the person who started it, in both visibility
        modes). One ledger query per request."""
        me = self.viewer.user_id
        rows = self.db.query(ReplaySession.session_id, ReplaySession.created_by).filter(
            ReplaySession.workspace_id == self.workspace.id)
        return {sid: self.admin or (created_by is not None and created_by == me)
                for sid, created_by in rows}

    # ── the readings ────────────────────────────────────────────────────────────────

    def row(self, row: dict[str, Any]) -> bool:
        return self.rule.row(row)

    def trace(self, payload: dict[str, Any]) -> bool:
        if self.everything:
            return True
        rule = self.rule
        meta = payload.get("meta") or {}
        if meta.get("provenance_complete") is False:
            return False
        services = meta.get("services") or ([meta["service"]] if meta.get("service") else [])
        sessions = meta.get("session_ids") or []
        if any(rule.withheld(sid) for sid in sessions):
            return False
        # every call the trace holds — each service under each session, or under none
        made = seconds(meta.get("start"))
        if any(not rule.reads(name, sid, made)
               for name in services for sid in sessions or [None]):
            return False
        if len(sessions) > 1 and any(not rule.known(sid) for sid in sessions):
            return False
        return rule.row(meta) or (
            not services and bool(sessions) and all(rule.known(sid) for sid in sessions)
        )

    def trace_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """Authorize root enrichment independently, without mutating the shared cache."""
        result = dict(row)
        root = result.pop("_root_enrichment", None)
        if not self.everything and root is not None:
            service = root.get("service")
            sessions = root.get("session_ids") or []
            if not sessions and _base(service) == _base(result.get("service")):
                # a root that names no session of its own is part of the row's call
                sessions = [result.get("session_id")]
            made = seconds(result.get("time"))
            if any(not self.rule.reads(service, sid, made) for sid in sessions or [None]):
                result.update(root_operation="trace", duration_ms=root["aggregate_duration_ms"])
        return result

    def session(self, payload: dict[str, Any]) -> bool:
        if self.everything:
            return True
        rows = payload.get("traces") or []
        if self.admin:
            # the by-id provenance check has already said the session is this
            # environment's; an administrator needs no ledger row to open it
            return all(self.row(row) for row in rows)
        return all(self.row(row) for row in rows) and (
            bool(rows) or self.rule.given(payload.get("session_id"))
        )

    def require_session(self, session_id: str, range_key: str = "7d") -> None:
        """Unknown external sessions require fresh metadata from a local runtime.

        No transcript/prompt data is fetched here. Existing ledger sessions need no
        AWS call — the documents a reader then uses are judged one by one
        (`records_guard`). Seven days matches the longest observability range.
        """
        if self.everything:
            return
        if self.rule.withheld(session_id):
            raise NotFoundError("observability.session_not_found", "session not found")
        if self.rule.known(session_id):
            return
        self.require_remote_session(session_id, observability.RANGE_HOURS[range_key])

    def require_remote_session(self, session_id: str, hours: int) -> None:
        """Authorize the complete remote source, even when a local id collides.

        A local ledger row proves only local transcript ownership. It cannot
        authorize an account-level aggregate or an evaluation engine's source.
        """
        if self.everything:
            return
        rows = observability.run_insights_queries(
            {"ownership": observability.q_session_provenance(session_id)}, hours,
            workspace=self.workspace,
        )["ownership"]
        if not self._readable_source(rows, session_id):
            raise NotFoundError("observability.session_not_found", "session not found")

    def require_remote_trace(self, trace_id: str, hours: int) -> None:
        """The trace's records are one service's, an agent of this environment the caller
        may see. Whose call it is needs its sessions: `trace`, asked of the payload."""
        if self.everything:
            return
        rows = observability.run_insights_queries(
            {"ownership": observability.q_trace_provenance(trace_id)}, hours,
            workspace=self.workspace,
        )["ownership"]
        if not self.rule.service(_one_source(rows)):
            raise NotFoundError("observability.trace_not_found", "trace not found")

    def require_remote_conversation(self, session_id: str, hours: int, *,
                                    source_ids: list[str] | None = None) -> None:
        """Check all sources the conversation reader consumes, not only its display id.

        An empty original/derived id is normal when all turns ran under another id.
        Every nonempty source must independently pass the rule; one readable source
        never excuses a foreign, unattributed or somebody else's contributor.
        Single-session evaluation readers retain their exact-id authorization.
        """
        if self.everything:
            return
        sources = source_ids if source_ids is not None else runtime_sessions.source_session_ids(
            self.db, self.workspace.id, session_id, self.viewer)
        if any(self.rule.withheld(sid) for sid in sources):
            raise NotFoundError("observability.session_not_found", "session not found")
        queries = {
            ("ownership" if index == 0 else f"ownership{index}"):
                (sid, observability.q_session_provenance(sid))
            for index, sid in enumerate(sources)
        }
        results = observability.run_insights_queries(
            {key: query for key, (_sid, query) in queries.items()}, hours,
            workspace=self.workspace)
        found = False
        for key, (sid, _query) in queries.items():
            rows = results[key]
            if not rows:
                continue
            if not self._readable_source(rows, sid):
                raise NotFoundError("observability.session_not_found", "session not found")
            found = True
        if not found:
            raise NotFoundError("observability.session_not_found", "session not found")

    def _readable_source(self, rows: list[dict[str, Any]], session_id: str) -> bool:
        """Everything recorded under `session_id` is ONE service's, and a call of that
        service under that session is the caller's to read."""
        return self.rule.reads(_one_source(rows), session_id)


def _one_source(rows: list[dict[str, Any]]) -> str | None:
    """The one service a provenance answer attributes every record to — None when the
    records are of several services, of none, or not all attributed."""
    if len(rows) != 1:
        return None
    row = rows[0]
    try:
        total, attributed, services = (
            float(row.get(key) or 0)
            for key in ("record_count", "attributed_count", "service_count")
        )
    except (TypeError, ValueError):
        return None
    service = row.get("service")
    if (math.isfinite(total) and total.is_integer() and total > 0
            and attributed == total and services == 1 and isinstance(service, str)):
        return service
    return None


def _base(service: Any) -> str | None:
    return service.split(".", 1)[0] if isinstance(service, str) and service else None


def _attribute(attrs: dict[str, Any], parent: str, name: str) -> Any:
    value = attrs.get(f"{parent}.{name}")
    nested = attrs.get(parent)
    return value if value is not None else nested.get(name) if isinstance(nested, dict) else None
