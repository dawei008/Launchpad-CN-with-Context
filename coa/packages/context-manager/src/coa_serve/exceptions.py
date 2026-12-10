# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Serve-layer orchestration exceptions.

Neutral home for cross-tier exceptions raised at the orchestration boundary.
Tier-specific safety exceptions (e.g. ``UnsafeSQLError``) stay with their
module (``tier2/sql_firewall.py``).

Each exception maps to a Smithy error shape in ``models/src/main/smithy/serve.smithy``
and carries the HTTP status code for handler-boundary serialization.
"""

from __future__ import annotations


class ServeError(Exception):
    """Base for all serve-layer typed errors."""

    status_code: int = 500
    error_type: str = "InternalError"

    def __init__(self, message: str):
        """Store the human-readable message and pass it to the base Exception."""
        self.message = message
        super().__init__(message)

    def to_dict(self, request_id: str) -> dict:
        """Serialize the error into the API's JSON error shape."""
        return {
            "error": self.error_type,
            "message": self.message,
            "requestId": request_id,
            "statusCode": self.status_code,
        }


class AccessDeniedError(ServeError):
    """SQL firewall data-level deny — HTTP 403."""

    status_code = 403
    error_type = "AccessDeniedError"

    def __init__(self, reason: str | None = None):
        """Record the internal deny reason without leaking it in the client message."""
        self.reason = reason
        super().__init__("Access denied")


class NamespaceScopeDeniedError(AccessDeniedError):
    """A SQL reference names an object outside the requested namespace — HTTP 403.

    Subclass of :class:`AccessDeniedError` (same 403 / ``AccessDeniedError`` client
    error type), but this is a *policy* denial that states policy rather than data,
    so — unlike a data-level deny — its reason IS surfaced in the client message.
    """

    def __init__(self, reason: str):
        """Surface the policy reason as the client message."""
        ServeError.__init__(self, reason)
        self.reason = reason


class ReadOnlyRequestError(ServeError):
    """The question asks to change data, and this service only reads - HTTP 403.

    Raised when the question's own text holds a formed statement that changes
    data or schema (``question_statement.holds_write_statement``, read before any
    model is asked), or when the first statement the SQL writer produced for it
    would (``sql_firewall.is_data_changing_statement``) or is the writer's
    ``NOT_ANSWERABLE_WRITE`` row (``tier2.strategy.is_write_request_sql``; the
    Ontop writer's row likewise). The statement is never run. Terminal, like :class:`AccessDeniedError`: no other
    way of answering is tried, because one that can only read would answer a
    different question (it would list the rows the asker wanted changed). In Deep
    Reasoning it ends the session from whichever SQL call raised it: the tools,
    the loop and the prefetch let it through instead of counting a miss.

    Not an :class:`AccessDeniedError`: it is about the request, not about the
    caller's rights, and the caller is told what happened. The sentence is fixed
    and quotes neither the statement nor a table.
    """

    status_code = 403
    error_type = "ReadOnlyError"
    MESSAGE = (
        "This request would change data. The data service only reads data, so nothing was run and no data was changed."
    )

    def __init__(self) -> None:
        """Carry the fixed sentence."""
        super().__init__(self.MESSAGE)


class QueryTranslationError(ServeError):
    """NL-to-SPARQL translation failed — HTTP 400."""

    status_code = 400
    error_type = "QueryTranslationError"


class AmbiguousReferenceError(ServeError):
    """A query names a table that more than one source or schema answers to — HTTP 400.

    A bare (unqualified) reference whose name exists in two or more of the
    namespace's sources cannot be attributed to one physical table, so the query
    is refused rather than run against a guessed source. Like
    :class:`NamespaceScopeDeniedError` this is a policy statement, so its message
    (the reference, its candidates, and how to proceed) is surfaced. It is a
    terminal outcome: the tier runner must let it propagate, as it does for
    :class:`AccessDeniedError`.
    """

    status_code = 400
    error_type = "AmbiguousReferenceError"


class DataSourceUnavailableError(ServeError):
    """Backend data source (OpenSearch, Neptune, Bedrock) unreachable — HTTP 502."""

    status_code = 502
    error_type = "DataSourceUnavailableError"


class StatementFailedError(ServeError):
    """The engine was reached and refused or failed the statement — HTTP 422.

    A column or table the statement names does not exist, its syntax is not the
    engine's, a value could not be converted, a division by zero. The data source
    is there: this is not :class:`DataSourceUnavailableError`, which a caller
    answers by trying again later. What is wrong is the statement, a metric's
    expression above all, and trying again changes nothing.

    The message says which metric and no more. What the engine said goes to the
    step's detail for the people who may read it (``engine_errors``).
    """

    status_code = 422
    error_type = "StatementFailedError"


class NamespaceNotFoundError(ServeError):
    """Namespace UUID does not exist — HTTP 404."""

    status_code = 404
    error_type = "NamespaceNotFoundError"


class NoResultError(ServeError):
    """A pinned resolution tier produced no result — HTTP 404.

    A metric/tier miss is a normal "no data found" outcome, NOT a server fault.
    When a caller pins a tier (``tierOverride``) and that tier yields nothing, the
    orchestrator raises this instead of an ``InternalError`` (500), so clients can
    tell "nothing matched" from "server broke" and must not retry a deterministic
    miss.
    """

    status_code = 404
    error_type = "NoResultError"

    def __init__(self, message: str = "No result for the requested tier", tier: int | None = None):
        """Record which pinned tier produced no result."""
        self.tier = tier
        super().__init__(message)
