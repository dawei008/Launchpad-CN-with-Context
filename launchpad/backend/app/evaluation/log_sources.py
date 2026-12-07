"""Which CloudWatch log sources are THIS environment's.

A log source is a service name and the log groups its telemetry is in. The logs are the
cloud ACCOUNT's — the shared spans log holds every environment's spans, and the account
holds other environments' and other tools' log groups — so "it is in the account" is not
"it is this environment's". A source is the environment's when the workspace's own ledger
says so:

* the service is an agent of the workspace, deleted agents included, by its EXACT service
  base — the names `TelemetryAccess.services` attributes telemetry by (a name that merely
  ends like one of ours is another service's);
* a log group is the shared spans log, or carries the runtime id of one of those agents
  (`/aws/bedrock-agentcore/runtimes/<runtime id>-<endpoint>`).

Asked by the log-source pickers, by a run and an online configuration over a log source,
of everybody who signs in — an administrator too. The open console (sign-in off: a local
operator who holds the account's own credentials) is not asked.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.evaluation.log_streams import SPANS_LOG_GROUP
from app.models.ledger import Agent
from app.routers.auth import enabled as auth_enabled


class EnvironmentSources:
    def __init__(self, db: Session, workspace_id: str):
        self._runtime_ids = [
            rid for (rid,) in db.query(Agent.resource_id).filter(
                Agent.workspace_id == workspace_id, Agent.resource_id.is_not(None)) if rid]
        self._services: set[str] = set()
        for rid in self._runtime_ids:
            base = rid.rsplit("-", 1)[0]
            self._services.update((base, f"harness_{base}", rid))

    def service(self, name: str | None) -> bool:
        return bool(name) and str(name).split(".", 1)[0] in self._services

    def group(self, name: str | None) -> bool:
        return bool(name) and (name == SPANS_LOG_GROUP or any(
            rid in name for rid in self._runtime_ids))


def environment_sources(db: Session, workspace_id: str) -> EnvironmentSources | None:
    """The rule of a console that people sign in to; None for the open console."""
    return EnvironmentSources(db, workspace_id) if auth_enabled() else None


def in_environment(db: Session, workspace_id: str, service_name: str | None,
                   groups: Iterable[str]) -> bool:
    """Whether the log source is this environment's — True for the open console."""
    sources = environment_sources(db, workspace_id)
    return sources is None or (
        sources.service(service_name) and all(sources.group(g) for g in groups))


def require_in_environment(db: Session, workspace_id: str, service_name: str | None,
                           groups: Iterable[str], *, code: str) -> None:
    """422 `code` unless the log source is this environment's (`EnvironmentSources`) — a
    run or an online configuration over another environment's logs is not started here."""
    sources = environment_sources(db, workspace_id)
    if sources is None:
        return
    if not sources.service(service_name) or not all(sources.group(g) for g in groups):
        raise AppError(
            code,
            "this log source is not this environment's: its service must be an agent of "
            "the workspace and its log groups the spans log or that agent's runtime groups",
            {"service_name": service_name}, status_code=422,
        )
