"""``GET /files/<ticket>``: downloads by one-time ticket (docs/cn/interfaces/api-auth.md, section 7).

In the China deployment a browser cannot use a presigned S3 ``GET`` URL, so the API hands out a *download
reference* instead - ``/files/<ticket>`` on the entry's own origin. Redeeming it here means, in this order: read
the ticket's record from the bucket the file is in; check that the record is one a minter could have written (the
eight rules); ask the authorizer whether this user may call the operation that returned the reference; claim the
ticket with a create-only write (single use, also across tasks); then read the object with the entry's role and
stream it with a fixed set of response headers.

The file is served from the origin that holds every user's token, and a namespace editor chooses the stored
content type of some of these objects: nothing stored on the object is passed through, the answer is always an
attachment, and its type is one of a short list or ``application/octet-stream``.

The reference implementation is ``coa_common.download_tickets``; the entry's image has no ``coa_common``, so the
rules are re-implemented and held to the shared vectors (``libs/common/tests/data/api_auth_vectors.json``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from aiohttp import web
from botocore.exceptions import BotoCoreError, ClientError

from .api_auth import MAX_AUTHORIZATION_BYTES, admit_user, fixed_json
from .authorizer import (
    AuthorizerClient,
    AuthorizerQuestion,
    AuthorizerUnavailableError,
    authorizer_event,
    method_arn,
)
from .backends import DOWNLOAD_STORES, BackendRegistry
from .config import EntryConfig
from .proxying import note
from .server import mark_authenticated
from .tokens import UserGate

logger = logging.getLogger(__name__)

TICKET_PREFIX = "download-tickets/"
MAX_RECORD_BYTES = 16384
MAX_TTL_SECONDS = 3600
CLOCK_SKEW_SECONDS = 300
_CHUNK_BYTES = 256 * 1024
_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x1f\x7f]")
_RECORD_KEYS = frozenset({"v", "store", "key", "exp", "sub", "authz"})
_AUTHZ_KEYS = frozenset({"httpMethod", "resource", "pathParameters"})
_CLAIM_LOST_CODES = frozenset({"PreconditionFailed", "ConditionalRequestConflict", "412", "409"})
_MISSING_CODES = frozenset({"NoSuchKey", "404", "NotFound"})
_SERVED_CONTENT_TYPES = frozenset({"text/turtle", "application/json", "application/x-yaml"})
_FIXED_HEADERS = {
    "Content-Disposition": "attachment",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "Cache-Control": "no-store",
}

_NOT_FOUND = {"message": "Not found"}
_GONE = {"message": "Download link expired or already used"}
_FORBIDDEN = {"message": "Forbidden"}
_UNAVAILABLE = {"message": "Downloads are not available"}


@dataclass(frozen=True, slots=True)
class _Operation:
    """An API operation whose response carries a download reference, and the object keys it hands out."""

    store: str
    http_method: str
    resource: str
    key: re.Pattern[str]
    already_encoded: frozenset[str] = frozenset()


# The complete list (contract section 7.2, rule 8). A record naming anything else is not a ticket.
_OPERATIONS = (
    _Operation(
        "ontology",
        "GET",
        "/namespaces/{namespaceId}/proposals/{proposalId}",
        re.compile(r"proposals/(?P<namespaceId>[^/]+)/(?P<proposalId>[^/]+)/[^/]+(?:/[^/]+)?/[^/]+\.(?:ttl|json)"),
    ),
    _Operation(
        "ontology",
        "GET",
        "/namespaces/{namespaceId}/ontologies/{ontologyId}/download",
        re.compile(r"downloads/(?P<namespaceId>[^/]+)/(?P<ontologyId>[^/]+)\.ttl"),
        frozenset({"ontologyId"}),  # the key already holds the percent-encoded IRI
    ),
    _Operation(
        "metric",
        "GET",
        "/namespaces/{namespaceId}/export-osi",
        re.compile(r"(?P<namespaceId>[^/]+)/exports/[^/]+/metrics\.osi\.yaml"),
    ),
)


@dataclass(frozen=True, slots=True)
class TicketRecord:
    """A record that passed the eight rules."""

    key: str
    expires_at: int
    subject: str | None
    http_method: str
    resource: str
    path_parameters: Mapping[str, str]

    def question(self) -> AuthorizerQuestion:
        """What the authorizer is asked, built from the record alone (contract section 7.3 step 4)."""
        path = self.resource
        for name, value in self.path_parameters.items():
            path = path.replace("{" + name + "}", value)  # values are already percent-encoded
        return AuthorizerQuestion(self.http_method, self.resource, path, self.path_parameters)


def parse_ticket(ticket: str) -> tuple[str, str] | None:
    """``(store, secret)`` of a syntactically valid ticket, else ``None``."""
    store, separator, secret = ticket.partition(".")
    if not separator or store not in DOWNLOAD_STORES or not _SECRET_RE.fullmatch(secret):
        return None
    return store, secret


def record_key(secret: str) -> str:
    """Object key of a ticket's record: the secret itself is never stored."""
    return f"{TICKET_PREFIX}{hashlib.sha256(secret.encode('ascii')).hexdigest()}.json"


def claim_key(secret: str) -> str:
    """Object key of a ticket's claim marker."""
    return f"{TICKET_PREFIX}{hashlib.sha256(secret.encode('ascii')).hexdigest()}.used"


def parse_record(body: bytes, store: str, now: int) -> TicketRecord | None:
    """The record if ``body`` is a ticket by the eight rules of contract section 7.2, else ``None``."""
    if len(body) > MAX_RECORD_BYTES:  # rule 1
        return None
    try:
        record = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:  # rule 2
        return None
    if not _is_int(record["v"]) or record["v"] != 1 or record["store"] != store:  # rule 3
        return None
    expires_at = record["exp"]
    if not _is_int(expires_at) or expires_at > now + MAX_TTL_SECONDS + CLOCK_SKEW_SECONDS:  # rule 4
        return None
    subject = record["sub"]
    if subject is not None and (not isinstance(subject, str) or not subject):  # rule 5
        return None
    authz = record["authz"]
    if not isinstance(authz, dict) or set(authz) != _AUTHZ_KEYS:  # rule 6
        return None
    parameters = authz["pathParameters"]
    if not isinstance(parameters, dict) or not all(
        isinstance(name, str) and isinstance(value, str) for name, value in parameters.items()
    ):
        return None
    key = record["key"]
    if not isinstance(key, str) or _CONTROL_CHARACTER_RE.search(key):  # rule 7
        return None
    if any(segment in ("", ".", "..") for segment in key.split("/")):
        return None
    for operation in _OPERATIONS:  # rule 8
        if (operation.store, operation.http_method, operation.resource) != (
            store,
            authz["httpMethod"],
            authz["resource"],
        ):
            continue
        match = operation.key.fullmatch(key)
        if match is None:
            return None
        expected = {
            name: value if name in operation.already_encoded else quote(value, safe="")
            for name, value in match.groupdict().items()
        }
        if expected != parameters:
            return None
        return TicketRecord(key, expires_at, subject, operation.http_method, operation.resource, dict(parameters))
    return None


def download_response_headers(stored_content_type: object, size: int) -> dict[str, str]:
    """The response headers of a redeemed download: exactly these, nothing stored on the object."""
    media_type = ""
    if isinstance(stored_content_type, str):
        media_type = stored_content_type.split(";", 1)[0].strip().lower()
    return {
        "Content-Type": media_type if media_type in _SERVED_CONTENT_TYPES else "application/octet-stream",
        **_FIXED_HEADERS,
        "Content-Length": str(size),
    }


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


class Downloads:
    """Redeems download tickets."""

    def __init__(
        self,
        *,
        config: EntryConfig,
        registry: BackendRegistry,
        authorizer: AuthorizerClient,
        s3_client: Callable[[], Any],
        clock: Callable[[], float] = time.time,
        user_gate: UserGate | None = None,
    ) -> None:
        """Create the handler. ``s3_client`` returns a boto3 S3 client (created on first use, in a worker).

        Without ``user_gate`` no ticket is redeemed (503): whose download it is cannot be told.
        """
        self._user_gate = user_gate
        self._config = config
        self._registry = registry
        self._authorizer = authorizer
        self._s3_factory = s3_client
        self._s3: Any = None
        self._clock = clock
        # S3 calls block; they run on their own small pool so that slow storage cannot starve the default one.
        self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="entry-s3")
        # store -> the bucket whose create-only write has been proven to work.
        self._proven: dict[str, str] = {}

    async def _s3_call(self, function: Callable[..., Any], /, **kwargs: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._pool, lambda: function(**kwargs))

    def _client(self) -> Any:
        if self._s3 is None:
            self._s3 = self._s3_factory()
        return self._s3

    # ── self-test ────────────────────────────────────────────────────────────────────────────────────────

    async def run(self) -> None:
        """Prove, per store, that the bucket enforces create-only writes; repeat for a new or failed store."""
        while True:
            await self.self_test()
            await asyncio.sleep(self.next_self_test_delay())

    def next_self_test_delay(self) -> float:
        """Seconds until the self-test should run again.

        A store that failed is retried at the configured interval. With nothing pending the wait is one
        registry refresh: that is when a new bucket name can appear, and a new bucket is tested before use.
        """
        buckets = self._registry.current.download_buckets
        pending = any(self._proven.get(store) != bucket for store, bucket in buckets.items())
        return self._config.download_self_test_retry_seconds if pending else self._config.backend_refresh_seconds

    async def self_test(self) -> None:
        """Run the self-test for every store whose current bucket has not passed it yet."""
        buckets = self._registry.current.download_buckets
        for store in list(self._proven):
            if buckets.get(store) != self._proven[store]:
                del self._proven[store]  # the bucket changed or went away: prove the new one first
        for store, bucket in buckets.items():
            if self._proven.get(store) == bucket:
                continue
            if await self._enforces_create_only(bucket):
                self._proven[store] = bucket
                logger.info("download_store_ready", extra={"fields": {"store": store}})
            else:
                logger.error("download_store_self_test_failed", extra={"fields": {"store": store}})

    async def _enforces_create_only(self, bucket: str) -> bool:
        """Two identical create-only writes: the first must succeed, the second must be refused (412 or 409)."""
        key = f"{TICKET_PREFIX}self-test-{secrets.token_hex(16)}.used"
        body = json.dumps({"selfTest": int(self._clock())}).encode("utf-8")

        def write() -> str:
            try:
                self._client().put_object(
                    Bucket=bucket, Key=key, Body=body, ContentType="application/json", IfNoneMatch="*"
                )
            except ClientError as error:
                return "refused" if _code(error) in _CLAIM_LOST_CODES else "error"
            except BotoCoreError:
                return "error"
            return "written"

        loop = asyncio.get_running_loop()
        try:
            first = await loop.run_in_executor(self._pool, write)
            second = await loop.run_in_executor(self._pool, write) if first == "written" else ""
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, the store is not proven
            logger.error("download_store_self_test_error", extra={"fields": {"error": type(exc).__name__}})
            return False
        return first == "written" and second == "refused"

    # ── redemption ───────────────────────────────────────────────────────────────────────────────────────

    async def handle(self, request: web.Request, rest: str) -> web.StreamResponse:
        """``GET /files/<rest>``; ``rest`` is everything after the prefix, query string included."""
        if request.method != "GET":
            # HEAD and OPTIONS included: nothing is read, asked or claimed. A HEAD must never spend a ticket.
            return fixed_json_with(405, {"message": "Method not allowed"}, {"Allow": "GET"})
        authorization = request.headers.get("Authorization")
        if (
            authorization is not None
            and len(authorization.encode("utf-8", "surrogateescape")) > MAX_AUTHORIZATION_BYTES
        ):
            return fixed_json(431, {"message": "Request header too large"})
        if authorization is None or not _is_bearer(authorization):
            return fixed_json(401, {"message": "Unauthorized"})
        # The same rule as for the API (the console's token, from the console host's address, still good),
        # before anything about a ticket is read or said.
        refusal = await admit_user(self._user_gate, request, authorization)
        if refusal is not None:
            return refusal
        ticket = parse_ticket(rest)  # a query string or anything after the ticket is not a ticket
        if ticket is None:
            return fixed_json(404, _NOT_FOUND)
        store, secret = ticket
        backends = self._registry.current
        bucket = backends.download_buckets.get(store)
        if bucket is None or backends.authorizer is None or backends.api_gateway is None:
            note(request, backend_missing="download store, authorizer or API")
            return fixed_json(503, _UNAVAILABLE)
        if self._proven.get(store) != bucket:
            note(request, refused="download store not proven")
            return fixed_json(503, _UNAVAILABLE)
        note(request, download_store=store)

        try:
            return await self._redeem(request, store, secret, bucket, authorization)
        except (ClientError, BotoCoreError) as error:
            # A storage problem is not a bad ticket: never 404 or 410.
            code = _code(error) if isinstance(error, ClientError) else type(error).__name__
            logger.error("download_storage_error", extra={"fields": {"store": store, "code": code}})
            return fixed_json(502, {"message": "Bad gateway"})

    async def _redeem(
        self, request: web.Request, store: str, secret: str, bucket: str, authorization: str
    ) -> web.StreamResponse:
        s3 = self._client()
        now = int(self._clock())

        # 2. The record, and whether it is a ticket at all.
        try:
            response = await self._s3_call(s3.get_object, Bucket=bucket, Key=record_key(secret))
        except ClientError as error:
            if _code(error) in _MISSING_CODES:
                return fixed_json(404, _NOT_FOUND)
            raise
        body = await self._s3_call(_read_up_to, stream=response["Body"], limit=MAX_RECORD_BYTES)
        record = parse_record(body, store, now)
        if record is None:
            return fixed_json(404, _NOT_FOUND)
        # 3. Expiry.
        if now >= record.expires_at:
            return fixed_json(410, _GONE)
        # 4. May this user call the operation that handed the reference out? Asked again now, whoever the
        #    ticket was minted for.
        backends = self._registry.current
        assert backends.authorizer is not None and backends.api_gateway is not None  # noqa: S101
        question = record.question()
        arn = method_arn(
            function=backends.authorizer,
            region=self._config.region,
            api_id=backends.api_gateway.api_id,
            stage=backends.api_gateway.stage,
            method=question.http_method,
            path=question.path,
        )
        try:
            answer = await self._authorizer.ask(
                backends.authorizer, authorizer_event(question, arn=arn, authorization=authorization)
            )
        except AuthorizerUnavailableError:
            note(request, authorizer="unavailable")
            return fixed_json(500, {"message": "Internal server error"})
        note(request, authorizer="allow" if answer.allowed else "deny", authorizer_ms=answer.latency_ms)
        if not answer.allowed:
            return fixed_json(403, _FORBIDDEN)
        subject = answer.context.get("sub") if isinstance(answer.context, dict) else None
        # 5. A ticket bound to a user is that user's only.
        if record.subject is not None and subject != record.subject:
            return fixed_json(403, _FORBIDDEN)
        if isinstance(subject, str):
            note(request, user=subject)
        # An authorized download is not evicted at a connection cap. The send deadline stays: it cuts only a
        # client that takes nothing of the file at all for that long, never a slow reader that is alive.
        mark_authenticated(request, streamed_answer=False)
        # 6. Claim: a create-only write. Losing it means the ticket has been used.
        try:
            await self._s3_call(
                s3.put_object,
                Bucket=bucket,
                Key=claim_key(secret),
                Body=json.dumps({"usedAt": now}).encode("utf-8"),
                ContentType="application/json",
                IfNoneMatch="*",
            )
        except ClientError as error:
            if _code(error) in _CLAIM_LOST_CODES:
                return fixed_json(410, _GONE)
            raise
        # 7. The object, read with the entry's role and streamed.
        try:
            stored = await self._s3_call(s3.get_object, Bucket=bucket, Key=record.key)
        except ClientError as error:
            if _code(error) in _MISSING_CODES:
                # Deleted or replaced between minting and now; the ticket stays spent.
                logger.error("download_object_missing", extra={"fields": {"store": store}})
                return fixed_json(404, _NOT_FOUND)
            raise
        return await self._stream(request, stored)

    async def _stream(self, request: web.Request, stored: Mapping[str, Any]) -> web.StreamResponse:
        size = int(stored["ContentLength"])
        stream = stored["Body"]
        response = web.StreamResponse(status=200, headers=download_response_headers(stored.get("ContentType"), size))
        try:
            await response.prepare(request)
            sent = 0
            while sent < size:
                chunk = await self._s3_call(stream.read, amt=min(_CHUNK_BYTES, size - sent))
                if not chunk:
                    break
                await response.write(chunk)
                sent += len(chunk)
            note(request, bytes_sent=sent)
            if sent != size:
                # The head has gone out with the full length: cut the connection rather than end a short body
                # as if it were complete.
                logger.error("download_truncated", extra={"fields": {"expected": size, "sent": sent}})
                response.force_close()
                if request.transport is not None:
                    request.transport.close()
                return response
            await response.write_eof()
            return response
        finally:
            await asyncio.get_running_loop().run_in_executor(self._pool, stream.close)


def _read_up_to(stream: Any, limit: int) -> bytes:
    """A stored object up to its end, or its first ``limit + 1`` bytes: a read may return less than was asked."""
    pieces: list[bytes] = []
    held = 0
    while held <= limit:
        piece = stream.read(amt=limit + 1 - held)
        if not piece:
            break
        pieces.append(piece)
        held += len(piece)
    return b"".join(pieces)


def fixed_json_with(status: int, body: object, headers: Mapping[str, str]) -> web.Response:
    """``fixed_json`` with extra headers."""
    response = fixed_json(status, body)
    response.headers.update(headers)
    return response


def _is_bearer(authorization: str) -> bool:
    scheme, separator, token = authorization.partition(" ")
    return scheme == "Bearer" and bool(separator) and bool(token.strip())


def download_s3_client(region: str) -> Callable[[], Any]:
    """A factory for the S3 client downloads use: header-signed SigV4, one attempt per call."""

    def create() -> Any:
        import boto3  # imported here so tests and tools need no AWS configuration
        from botocore.config import Config

        return boto3.client(
            "s3",
            region_name=region,
            config=Config(
                signature_version="s3v4",
                # One attempt: a create-only write that is retried after a lost answer would be refused by its
                # own first attempt and read as "ticket already used".
                retries={"total_max_attempts": 1, "mode": "standard"},
                connect_timeout=5,
                read_timeout=30,
                max_pool_connections=32,
            ),
        )

    return create
