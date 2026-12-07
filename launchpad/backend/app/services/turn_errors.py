"""What the sender of a turn is told when the turn fails.

A turn is a business user's to send on every entrance — Chat, the public `/v1` API, the
console's test invoke — so the answer to a failed one is written for somebody who may know
nothing about the deployment: a platform sentence per code and, in `detail`, classification
tokens only. Nothing an upstream wrote goes out: not botocore's `An error occurred (…) when
calling …` framing, not the AWS message (the IAM sentence names this deployment's role ARN,
account and instance id), not a transport error's endpoint URL (the runtime ARN is inside),
and not the text the agent's runtime failed with (the AgentCore SDK's terminal error frame is
`str(exc)` of whatever the agent loop raised — as a rule another service's error sentence).
The text goes to the backend log, bounded and with credential pairs redacted; the runtime's
own trace keeps it for whoever may read that conversation's trace.

ONE function, :func:`turn_failure`, asked wherever a turn's failure becomes an answer:
``chat.chat_stream`` (the `error` event of Chat and of `/v1 …/invoke-stream`, and with it
the transcript row and the turn event log a reattach replays), the turn driver's own failure
(``chat_turns``) and the sync chain's SDK error frame (``invoke.invoke_agent_text``). The
exception handlers answer the sync entrances' AWS failures with the same sentences
(``core.errors.public_aws_error``). Never build an `error` event or a turn's envelope from
``str(exc)``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from botocore.exceptions import ClientError

from app.core.errors import (
    TRANSPORT_ERROR_MESSAGES,
    AppError,
    aws_error_code,
    mapped_transport_error,
    public_aws_error,
)
from app.services.agentcore import runtime as rt

logger = logging.getLogger("launchpad.turn")

RUNTIME_ERROR_MESSAGE = "the agent's runtime reported an error"
TURN_FAILED_MESSAGE = "the turn could not be completed"

# An exception class name as a frame may carry it (`ReadTimeout`, `EventStreamError`,
# `botocore.errorfactory.ThrottlingException`): the one piece of a frame that is a token.
# Anything else in that field is text, and is dropped.
_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")


def _type_name(value: Any) -> str | None:
    return value if isinstance(value, str) and _TYPE_NAME.fullmatch(value) else None


def _translate(exc: BaseException) -> AppError:
    if isinstance(exc, rt.SdkStreamError):
        # 502 `agent.runtime_error`: the runtime answered, with a
        # failure. The caller learns which exception class the runtime named and whether a
        # retry is worth it (the ONE upstream-transient predicate) — not the text.
        detail: dict[str, Any] = {"transient": bool(rt.is_upstream_transient(exc))}
        error_type = _type_name(exc.error_type)
        message = RUNTIME_ERROR_MESSAGE
        if error_type:
            detail["error_type"] = error_type
            message = f"{message} ({error_type})"
        return AppError("agent.runtime_error", message, detail, status_code=502)
    if rt.is_runtime_not_ready(exc):
        # 503 `agent.runtime_starting`: AgentCore had no environment for the session
        # yet. The chain's own client answers this before it gets here (`rt.turn_client`,
        # after sending the turn again where that is safe); a path that did not go through
        # it reads the same sentence.
        return rt.runtime_starting_error()
    if isinstance(exc, ClientError):
        public = public_aws_error(exc)
        if public is not None:
            return public
        return AppError(
            "agent.turn_failed",
            TURN_FAILED_MESSAGE,
            {"error_type": type(exc).__name__, "aws_error_code": aws_error_code(exc)},
            status_code=502,
        )
    transport = mapped_transport_error(exc)
    if transport is not None:
        status, code = transport
        return AppError(
            code, TRANSPORT_ERROR_MESSAGES[code], {"error_type": type(exc).__name__},
            status_code=status,
        )
    return AppError(
        "agent.turn_failed", TURN_FAILED_MESSAGE, {"error_type": type(exc).__name__},
        status_code=502,
    )


def turn_failure(
    exc: BaseException, *, agent_id: str | None = None, session_id: str | None = None
) -> AppError:
    """The envelope the sender of a turn reads for ``exc``.

    An ``AppError`` is the platform's own sentence and is returned as it is. Anything else
    becomes a static per-code sentence — `agent.runtime_error` for the runtime's error frame,
    `agent.runtime_starting` for AgentCore having no environment for the session yet,
    the `aws.*` code with its generic sentence for an AWS answer or a transport failure,
    `agent.turn_failed` for the rest — and what the exception said is logged here, once,
    with the agent and the conversation it belongs to (and the traceback for a failure no
    sentence names, which a sync entrance would have left in the log as a bare 500)."""
    if isinstance(exc, AppError):
        return exc
    failure = _translate(exc)
    logger.warning(
        "turn failed (agent %s, session %s) → %s %s: %s",
        agent_id or "?",
        session_id or "?",
        failure.status_code,
        failure.code,
        rt.redact_secret_pairs(rt.bounded_error_text(f"{type(exc).__name__}: {exc}")),
        exc_info=exc if failure.code == "agent.turn_failed" else None,
    )
    return failure
