# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""One-time download tickets, for deployments where a browser cannot use a presigned GET.

Where S3 refuses query-string-authenticated reads, the API returns a download reference
(``/files/<ticket>``) instead of a presigned GET URL, and the unified entry serves the
object after checking the ticket. A ticket is a random secret; what it stands for is a
small record in the same bucket as the object, stored under the hash of the secret.
Redeeming re-authorizes the user for the API operation that returned the reference and
then claims the ticket with a create-only write, so it works once.

``COA_DOWNLOAD_DELIVERY`` selects the behaviour; unset means presigned URLs, as stock.
Minting runs in the services that presign in stock. :func:`redeem_download_ticket` is
the reference implementation of the entry's side. Contract:
``docs/cn/interfaces/api-auth.md`` §7.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple
from urllib.parse import quote

from botocore.exceptions import ClientError

DELIVERY_ENV = "COA_DOWNLOAD_DELIVERY"
DELIVERY_PRESIGNED = "presigned"
DELIVERY_ENTRY_TICKET = "entry-ticket"

REFERENCE_PREFIX = "/files/"
TICKET_PREFIX = "download-tickets/"
# A ticket lives as long as the presigned URL it replaces, and never longer than this.
MAX_TTL_SECONDS = 3600
# Tolerated difference between the minter's clock and the redeemer's.
_CLOCK_SKEW_SECONDS = 300
_MAX_RECORD_BYTES = 16384
_RECORD_VERSION = 1

_SECRET_BYTES = 32
_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x1f\x7f]")


class _Operation(NamedTuple):
    """One API operation whose response may carry a download reference.

    ``key`` is the shape of the objects that operation hands out. Its named groups are
    the operation's path parameters, so a ticket can only pair the operation with an
    object that belongs to the namespace (and proposal or ontology) being authorized.
    ``encoded`` names the groups the key stores already percent-encoded.
    """

    store: str
    http_method: str
    resource: str
    key: re.Pattern[str]
    encoded: frozenset[str] = frozenset()


# The complete list (contract §7.1). A record naming any other operation is not a ticket.
_OPERATIONS: tuple[_Operation, ...] = (
    _Operation(
        "ontology",
        "GET",
        "/namespaces/{namespaceId}/proposals/{proposalId}",
        # proposals/<ns>/<proposal>/<version, one or two segments>/<artifact>.ttl|.json
        re.compile(r"proposals/(?P<namespaceId>[^/]+)/(?P<proposalId>[^/]+)/[^/]+(?:/[^/]+)?/[^/]+\.(?:ttl|json)"),
    ),
    _Operation(
        "ontology",
        "GET",
        "/namespaces/{namespaceId}/ontologies/{ontologyId}/download",
        # downloads/<ns>/<percent-encoded ontology IRI>.ttl
        re.compile(r"downloads/(?P<namespaceId>[^/]+)/(?P<ontologyId>[^/]+)\.ttl"),
        frozenset({"ontologyId"}),
    ),
    _Operation(
        "metric",
        "GET",
        "/namespaces/{namespaceId}/export-osi",
        # <ns>/exports/<export id>/metrics.osi.yaml
        re.compile(r"(?P<namespaceId>[^/]+)/exports/[^/]+/metrics\.osi\.yaml"),
    ),
)
_STORES = frozenset(operation.store for operation in _OPERATIONS)
_RECORD_KEYS = frozenset({"v", "store", "key", "exp", "sub", "authz"})
_AUTHZ_KEYS = frozenset({"httpMethod", "resource", "pathParameters"})
_CLAIM_LOST_CODES = frozenset({"PreconditionFailed", "ConditionalRequestConflict", "412", "409"})
_MISSING_CODES = frozenset({"NoSuchKey", "404", "NotFound"})


# Media types a download may be served as. The stored type of an object is not trusted:
# proposal artifacts are uploaded with a presigned PUT whose Content-Type is unsigned.
_SERVED_CONTENT_TYPES = frozenset({"text/turtle", "application/json", "application/x-yaml"})
_FALLBACK_CONTENT_TYPE = "application/octet-stream"


class DownloadAuthz(NamedTuple):
    """The API operation a user must be allowed to call to redeem a ticket.

    In the form the authorizer Lambda takes: the resource template and the path
    parameters as API Gateway delivers them (still percent-encoded).
    """

    http_method: str
    resource: str
    path_parameters: dict[str, str]


class RedeemedDownload(NamedTuple):
    """The object a redeemed ticket stands for."""

    bucket: str
    key: str


class DownloadTicketError(Exception):
    """A ticket was not redeemed. ``status`` and ``message`` are the HTTP answer."""

    status = 500
    message = "Internal server error"

    def __init__(self) -> None:
        """Carry the class's fixed message; a refusal never says more than that."""
        super().__init__(self.message)


class TicketNotFoundError(DownloadTicketError):
    """No such ticket: malformed, unknown, or a record no minter would have written."""

    status = 404
    message = "Not found"


class TicketExpiredError(DownloadTicketError):
    """The ticket's lifetime is over."""

    status = 410
    message = "Download link expired or already used"


class TicketUsedError(DownloadTicketError):
    """The ticket has been redeemed before."""

    status = 410
    message = "Download link expired or already used"


class TicketForbiddenError(DownloadTicketError):
    """The user may not call the operation the ticket came from, or is not the ticket's user."""

    status = 403
    message = "Forbidden"


class DownloadStoreUnavailableError(DownloadTicketError):
    """The ticket names a store whose bucket the redeemer has not been told."""

    status = 503
    message = "Downloads are not available yet"


def entry_ticket_downloads() -> bool:
    """Whether download URLs are entry tickets (``True``) or presigned GET URLs (``False``).

    ``COA_DOWNLOAD_DELIVERY`` unset or ``presigned`` is the stock behaviour. Any other
    value than ``entry-ticket`` raises, so a typo fails the request instead of handing
    out a URL of the wrong kind.
    """
    value = os.environ.get(DELIVERY_ENV)
    if value is None or value == DELIVERY_PRESIGNED:
        return False
    if value == DELIVERY_ENTRY_TICKET:
        return True
    raise ValueError(f"{DELIVERY_ENV} must be '{DELIVERY_PRESIGNED}' or '{DELIVERY_ENTRY_TICKET}'")


def is_download_reference(value: object) -> bool:
    """Whether ``value`` is a download reference rather than a URL."""
    return isinstance(value, str) and value.startswith(REFERENCE_PREFIX)


def _is_string_map(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


def _segment(value: str) -> str:
    """``value`` as one path segment, percent-encoded the way API Gateway delivers a path parameter."""
    return quote(value, safe="")


def proposal_authz(namespace: str, proposal_id: str) -> DownloadAuthz:
    """Authorization of a proposal artifact download: ``GET …/proposals/{proposalId}``."""
    return DownloadAuthz(
        "GET",
        "/namespaces/{namespaceId}/proposals/{proposalId}",
        {"namespaceId": _segment(namespace), "proposalId": _segment(proposal_id)},
    )


def ontology_download_authz(namespace: str, ontology_id: str) -> DownloadAuthz:
    """Authorization of an ontology download: ``GET …/ontologies/{ontologyId}/download``."""
    return DownloadAuthz(
        "GET",
        "/namespaces/{namespaceId}/ontologies/{ontologyId}/download",
        {"namespaceId": _segment(namespace), "ontologyId": _segment(ontology_id)},
    )


def osi_export_authz(namespace: str) -> DownloadAuthz:
    """Authorization of an OSI export download: ``GET …/export-osi``."""
    return DownloadAuthz("GET", "/namespaces/{namespaceId}/export-osi", {"namespaceId": _segment(namespace)})


def _valid_target(store: Any, key: Any, authz: DownloadAuthz) -> bool:
    """Whether ``authz`` is an operation that hands out ``key`` from ``store``.

    All of: the operation is on the list for the store; its path parameters are exactly
    the operation's; the key has the shape that operation serves; and the namespace
    (and proposal or ontology) in the key are the ones in the path parameters. So a
    record cannot name an operation everyone may call, nor pair an allowed operation
    with another namespace's object.
    """
    if not isinstance(store, str) or not isinstance(key, str) or not _is_string_map(authz.path_parameters):
        return False
    if _CONTROL_CHARACTER_RE.search(key) or any(segment in ("", ".", "..") for segment in key.split("/")):
        return False
    for operation in _OPERATIONS:
        if (operation.store, operation.http_method, operation.resource) != (store, authz.http_method, authz.resource):
            continue
        match = operation.key.fullmatch(key)
        if match is None:
            return False
        expected = {
            name: value if name in operation.encoded else _segment(value) for name, value in match.groupdict().items()
        }
        return expected == authz.path_parameters
    return False


def _record_key(secret: str) -> str:
    return f"{TICKET_PREFIX}{hashlib.sha256(secret.encode('ascii')).hexdigest()}.json"


def _claim_key(secret: str) -> str:
    return f"{TICKET_PREFIX}{hashlib.sha256(secret.encode('ascii')).hexdigest()}.used"


def _now(now: int | None) -> int:
    return int(time.time()) if now is None else now


def mint_download_ticket(
    s3: Any,
    *,
    bucket: str,
    store: str,
    key: str,
    authz: DownloadAuthz,
    expires_in: int,
    subject: str | None = None,
    now: int | None = None,
) -> str:
    """Write a ticket record for ``key`` and return its download reference.

    ``s3`` is the client the caller presigns with in stock; the record goes to
    ``bucket``, the bucket ``key`` is in. ``authz`` is the API operation whose response
    carries the reference; ``subject`` the OIDC subject of the caller when the minter
    knows it. Raises ``ValueError`` for a target the redeemer would not serve.
    """
    if not isinstance(bucket, str) or not bucket:
        raise ValueError("bucket")
    if not _valid_target(store, key, authz):
        raise ValueError(f"not a downloadable object of store {store!r} in the authorized namespace")
    if isinstance(expires_in, bool) or not isinstance(expires_in, int) or not 0 < expires_in <= MAX_TTL_SECONDS:
        raise ValueError(f"expires_in must be an integer from 1 to {MAX_TTL_SECONDS}")
    if subject is not None and (not isinstance(subject, str) or not subject):
        raise ValueError("subject")
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    record = {
        "v": _RECORD_VERSION,
        "store": store,
        "key": key,
        "exp": _now(now) + expires_in,
        "sub": subject,
        "authz": {
            "httpMethod": authz.http_method,
            "resource": authz.resource,
            "pathParameters": dict(authz.path_parameters),
        },
    }
    s3.put_object(
        Bucket=bucket,
        Key=_record_key(secret),
        Body=json.dumps(record, separators=(",", ":")).encode("utf-8"),
        ContentType="application/json",
    )
    return f"{REFERENCE_PREFIX}{store}.{secret}"


def _error_code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _read_record(s3: Any, bucket: str, secret: str) -> Any:
    try:
        response = s3.get_object(Bucket=bucket, Key=_record_key(secret))
    except ClientError as error:
        if _error_code(error) in _MISSING_CODES:
            raise TicketNotFoundError from error
        raise
    body = response["Body"].read(_MAX_RECORD_BYTES + 1)
    if len(body) > _MAX_RECORD_BYTES:
        raise TicketNotFoundError
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise TicketNotFoundError from error


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_record(record: Any, store: str) -> tuple[str, int, str | None, DownloadAuthz]:
    """Key, expiry, subject and authorization of a record, or ``TicketNotFoundError``.

    The record is checked as strictly as a minter builds it (:func:`_valid_target`):
    whoever can write under the ticket prefix must still not be able to point a ticket
    at another store, at an operation other than the ones that hand out downloads, or
    at an object that does not belong to the namespace and resource being authorized.
    """
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
        raise TicketNotFoundError
    if not _is_int(record["v"]) or record["v"] != _RECORD_VERSION or record["store"] != store:
        raise TicketNotFoundError
    raw_authz = record["authz"]
    if not isinstance(raw_authz, dict) or set(raw_authz) != _AUTHZ_KEYS:
        raise TicketNotFoundError
    authz = DownloadAuthz(raw_authz["httpMethod"], raw_authz["resource"], raw_authz["pathParameters"])
    if not _valid_target(store, record["key"], authz):
        raise TicketNotFoundError
    subject = record["sub"]
    if subject is not None and (not isinstance(subject, str) or not subject):
        raise TicketNotFoundError
    if not _is_int(record["exp"]):
        raise TicketNotFoundError
    return record["key"], record["exp"], subject, authz


def redeem_download_ticket(
    s3: Any,
    *,
    buckets: Mapping[str, str],
    ticket: str,
    authorize: Callable[[DownloadAuthz], Mapping[str, Any] | None],
    now: int | None = None,
) -> RedeemedDownload:
    """Check and claim ``ticket``; return the object to serve.

    ``buckets`` maps a store name to its bucket. ``authorize`` asks the authorizer
    whether the requesting user may call the given operation and returns the
    authorizer's context when allowed, ``None`` when not. Raises a
    :class:`DownloadTicketError`; any other S3 error propagates (a permission problem
    is not a bad ticket).

    The order matters: the user is authorized before the ticket is claimed, so someone
    who may not use a ticket cannot spend it; the claim is a create-only write, so of
    several concurrent redemptions exactly one succeeds.
    """
    if not isinstance(ticket, str):
        raise TicketNotFoundError
    store, _, secret = ticket.partition(".")
    if store not in _STORES or not _SECRET_RE.fullmatch(secret):
        raise TicketNotFoundError
    bucket = buckets.get(store)
    if not isinstance(bucket, str) or not bucket:
        raise DownloadStoreUnavailableError
    key, expires_at, subject, authz = _parse_record(_read_record(s3, bucket, secret), store)
    current = _now(now)
    if expires_at > current + MAX_TTL_SECONDS + _CLOCK_SKEW_SECONDS:
        raise TicketNotFoundError
    if current >= expires_at:
        raise TicketExpiredError
    context = authorize(authz)
    if context is None:
        raise TicketForbiddenError
    if subject is not None and context.get("sub") != subject:
        raise TicketForbiddenError
    try:
        s3.put_object(
            Bucket=bucket,
            Key=_claim_key(secret),
            Body=json.dumps({"usedAt": current}).encode("utf-8"),
            ContentType="application/json",
            IfNoneMatch="*",
        )
    except ClientError as error:
        if _error_code(error) in _CLAIM_LOST_CODES:
            raise TicketUsedError from error
        raise
    return RedeemedDownload(bucket=bucket, key=key)


def download_response_headers(stored_content_type: object) -> dict[str, str]:
    """Response headers for a redeemed download, served from the entry's own origin.

    That origin holds every user's session, and whoever may edit a namespace chooses the
    stored ``Content-Type`` of a proposal artifact. So nothing stored is passed through:
    the type is one of a short list or ``application/octet-stream`` (parameters dropped),
    the body is always an attachment, and a document that is rendered anyway runs in a
    sandbox without script or network. The stored ``Content-Disposition`` is not used.
    """
    media_type = ""
    if isinstance(stored_content_type, str):
        media_type = stored_content_type.split(";", 1)[0].strip().lower()
    return {
        "Content-Type": media_type if media_type in _SERVED_CONTENT_TYPES else _FALLBACK_CONTENT_TYPE,
        "Content-Disposition": "attachment",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Cache-Control": "no-store",
    }
