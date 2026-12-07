"""The invoke contract of an agent row, and of an externally-owned one in particular.

Every invoke entrance asks ``require_invoke_capability`` first. A row the platform
deployed is invokable while it is active. A row with ``method = DISCOVERED_METHOD``
points at a Runtime (or, with ``spec.discovery.resource_type = "harness"``, a managed
Harness) that somebody else owns; nothing in this build creates such a row, and one
that a ledger already holds is judged by what its ``spec.discovery`` snapshot recorded.
"""

from typing import Any

from app.core.errors import AppError
from app.models.ledger import Agent

DISCOVERED_METHOD = "discovered_runtime"
HARNESS_RESOURCE_TYPE = "harness"
AGENT_PROTOCOLS = {"http", "a2a"}

_HARNESS_MANAGED_CAPABILITY = {
    "eligible": False,
    "reason_code": "harness-managed",
    "reason": (
        "This runtime is the backing runtime of a managed Harness; it cannot be "
        "imported or invoked directly."
    ),
}


def _runtime_invoke_capability(
    protocol: str, aws_status: str, authorizer_type: str, artifact_type: str = "unknown"
) -> dict[str, Any]:
    if artifact_type == "harness":
        return dict(_HARNESS_MANAGED_CAPABILITY)
    if protocol == "mcp":
        return {
            "eligible": False,
            "reason_code": "not-agent-protocol",
            "reason": "MCP runtimes are not invokable as agents.",
        }
    if protocol not in AGENT_PROTOCOLS:
        return {
            "eligible": False,
            "reason_code": "unsupported-protocol",
            "reason": f"Runtime protocol '{protocol}' is not supported.",
        }
    if authorizer_type != "none":
        return {
            "eligible": False,
            "reason_code": "external-authorizer",
            "reason": "This Runtime uses an external custom JWT authorizer.",
        }
    if aws_status != "READY":
        return {
            "eligible": False,
            "reason_code": "runtime-not-ready",
            "reason": f"Runtime status is {aws_status or 'UNKNOWN'}, not READY.",
        }
    return {"eligible": True, "reason_code": None, "reason": None}


def _harness_invoke_capability(aws_status: str, authorizer_type: str) -> dict[str, Any]:
    """An imported harness is invokable only through InvokeHarness with SigV4.

    Deliberately NOT ``_runtime_invoke_capability``: its ``harness`` artifact arm
    means "backing runtime of a harness", which is the opposite verdict.
    """
    if authorizer_type != "none":
        return {
            "eligible": False,
            "reason_code": "external-authorizer",
            "reason": "This Harness uses an external custom JWT authorizer.",
        }
    if aws_status != "READY":
        return {
            "eligible": False,
            "reason_code": "harness-not-ready",
            "reason": f"Harness status is {aws_status or 'UNKNOWN'}, not READY.",
        }
    return {"eligible": True, "reason_code": None, "reason": None}


def is_discovered_harness(agent: Agent) -> bool:
    """True for an imported (externally owned) managed Harness."""
    if agent.method != DISCOVERED_METHOD:
        return False
    discovery = (agent.spec or {}).get("discovery") or {}
    return discovery.get("resource_type") == HARNESS_RESOURCE_TYPE


def invoke_capability(agent: Agent) -> dict[str, Any]:
    """Project the one invoke contract consumed by API and frontend surfaces."""
    if agent.status != "active" or not agent.arn:
        return {
            "eligible": False,
            "reason_code": "not-active",
            "reason": "The agent is not active.",
        }
    if agent.method != DISCOVERED_METHOD:
        return {"eligible": True, "reason_code": None, "reason": None}

    spec = agent.spec or {}
    discovery = spec.get("discovery") or {}
    if discovery.get("resource_type") == HARNESS_RESOURCE_TYPE:
        return _harness_invoke_capability(
            str(discovery.get("aws_status") or "UNKNOWN").upper(),
            str(discovery.get("authorizer_type") or "none").lower(),
        )
    return _runtime_invoke_capability(
        str(spec.get("protocol") or "unknown").lower(),
        str(discovery.get("aws_status") or "UNKNOWN").upper(),
        str(discovery.get("authorizer_type") or "unknown").lower(),
        str(discovery.get("artifact_type") or "unknown").lower(),
    )


def require_invoke_capability(agent: Agent) -> None:
    capability = invoke_capability(agent)
    if capability["eligible"]:
        return
    if agent.method != DISCOVERED_METHOD and capability["reason_code"] == "not-active":
        raise AppError("agent.not_active", "agent is not active", status_code=409)
    raise AppError(
        "agent.invoke_not_supported",
        capability["reason"],
        {"reason_code": capability["reason_code"]},
        status_code=409,
    )


