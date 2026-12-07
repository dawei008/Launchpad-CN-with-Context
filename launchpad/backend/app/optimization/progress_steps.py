"""Coded progress lines of a Runtime canary action.

A canary action reports progress through a plain ``Callable[[str], None]`` (``run_action``
persists it on the row, the console shows it while the action runs). :func:`step` builds
a :class:`Step`: the English sentence as the ``str`` (what every ``progress`` / ``log``
callable takes and the stored ``progress`` text holds), plus a stable ``code`` and its
``params`` that ``run_action`` stores additively
(``progress_detail``) and the console words in either language. Same pattern as the verdict
reasons (``verdict.reason_of``).

The lines the shared deployer helpers write through the canary's ``log`` while a candidate
is built are coded too: the deploy-time policy summary
(``policy_enforcement.DeployPolicy.summary``) and skill bundling
(``deployer/zip_runtime``). A deploy job logs the same lines as their text. A plain line
from anywhere else carries no code; the console falls back to its text.
"""

from __future__ import annotations

from typing import Any

# every code a canary-owned call site emits — the console's `CANARY_PROGRESS_CODES` mirrors it
STEP_CODES = frozenset({
    # canary_service
    "creating_online_config", "stopping_ab_test", "reading_current_version",
    "minting_candidate", "opening_ab_test", "replaying_sessions", "aggregating_evidence",
    "shifting_traffic", "recording_promotion", "rolling_forward", "deleting_artifact",
    "tearing_down", "waiting_endpoints_gone",
    # canary_infra
    "current_version", "candidate_artifact", "candidate_published",
    "candidate_runtime_status", "pinning_endpoint", "endpoint_status",
    "default_endpoint_status",
    "promoting_stable_endpoint", "stable_endpoint_status", "runtime_gone",
    "endpoint_listing_failed", "endpoints_still_listed", "endpoint_already_gone",
    # traffic
    "dispatching_replay", "worker_progress",
    # the shared deployer helpers a candidate build goes through
    "policy_not_evaluated", "policy_system_exempt", "policy_no_gateway_tools",
    "policy_rendered",
    "skills_bundled", "skill_too_large", "skill_object_outside_bundle", "skill_refused",
    "skill_download_failed",
})


class Step(str):
    """A progress line: the English text as the ``str``, plus ``code`` and ``params``."""

    code: str
    params: dict[str, Any]

    def __new__(cls, code: str, text: str, **params: Any) -> Step:
        obj = super().__new__(cls, text)
        obj.code = code
        obj.params = params
        return obj


def step(code: str, text: str, **params: Any) -> Step:
    if code not in STEP_CODES:
        raise ValueError(f"unknown canary progress code {code!r}")
    return Step(code, text, **params)


def detail_of(message: str) -> dict[str, Any] | None:
    """``{code, params}`` of a coded line; ``None`` for plain text."""
    if isinstance(message, Step):
        return {"code": message.code, "params": dict(message.params)}
    return None
