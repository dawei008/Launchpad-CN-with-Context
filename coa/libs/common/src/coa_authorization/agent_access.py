# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Shared contract of the agent-access route: the Cedar action and the authorizer's marks.

Whether the deployment's agent endpoint serves a namespace ("open to agents") is
changed through ``PUT`` / ``DELETE /namespaces/{namespaceId}/agent-access``. The
control-plane authorizer decides the request with the action below and says what it
decided in the authorizer context; the handler behind the route writes only what
that mark names. This module is the one definition of the names, so the producer and
the consumer cannot drift apart.

* ``DECISION_KEY`` — on an allowed ``PUT`` or ``DELETE`` only, and only when Cedar
  made the decision (never in the roles-table-less dev mode): ``"<METHOD> <namespaceId>"``,
  the method and the namespace the action was allowed for. The handler refuses a
  write whose mark is absent or names another method or namespace.
* ``CAN_CHANGE_KEY`` — on an allowed ``GET``: ``"true"`` when the caller would be
  allowed the action on that namespace, else ``"false"``. Fails closed: an
  evaluation error, an agent's token and the dev mode all yield ``"false"``.

Only the string ``"true"`` grants; every other value withholds.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

MANAGE_AGENT_ACCESS_ACTION = "manageAgentAccess"
AGENT_ACCESS_RESOURCE = "/namespaces/{namespaceId}/agent-access"

DECISION_KEY = "agentAccessDecision"
CAN_CHANGE_KEY = "canManageAgentAccess"

WRITE_METHODS: frozenset[str] = frozenset({"PUT", "DELETE"})


def decision_mark(method: str, namespace_id: str) -> str:
    """The value of ``DECISION_KEY`` for an allowed write of ``namespace_id``."""
    return f"{method} {namespace_id}"


def decided_for(authorizer_context: Mapping[str, Any] | None, method: str, namespace_id: str) -> bool:
    """Whether the authorizer allowed exactly this write: this method on this namespace."""
    if not authorizer_context or method not in WRITE_METHODS or not namespace_id:
        return False
    return authorizer_context.get(DECISION_KEY) == decision_mark(method, namespace_id)


def may_change(authorizer_context: Mapping[str, Any] | None) -> bool:
    """Whether the authorizer said the caller may open or close the namespace it read."""
    if not authorizer_context:
        return False
    return str(authorizer_context.get(CAN_CHANGE_KEY, "")).lower() == "true"
