"""``/api/`` (private API Gateway) and ``/idp/`` (identity provider inside the VPC): plain reverse proxying."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import unquote

import aiohttp
from aiohttp import web
from yarl import URL

from . import applications
from .backends import API_INVOKE_URL, BackendRegistry
from .bundled_idp import REGISTRATION_PATH, idp_methods
from .config import EntryConfig
from .headers import forwardable_request_headers, forwardable_response_headers, forwarding_metadata
from .proxying import (
    BodyLimits,
    BodyTimeoutError,
    BodyTooLargeError,
    body_timeout_response,
    declared_length,
    iter_body,
    json_error,
    note,
    read_body,
    relay,
)

logger = logging.getLogger(__name__)

_API_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "DELETE"})


class Forwarder:
    """Forwards a request to an upstream base URL with the path the router decided on."""

    def __init__(self, *, config: EntryConfig, registry: BackendRegistry, session: aiohttp.ClientSession) -> None:
        """Create the forwarder."""
        self._config = config
        self._registry = registry
        self._session = session
        self.registrations = applications.SubmissionWindow(
            per_address=config.registration_per_address,
            total=config.registration_total,
            window_seconds=config.registration_window_seconds,
        )

    async def api(self, request: web.Request, upstream_target: str) -> web.StreamResponse:
        """``/api/<rest>`` → ``<api-invoke-url>/<rest>``. ``Authorization`` passes through for the Lambda authorizer."""
        if request.method not in _API_METHODS:
            return json_error(405, "Method not allowed.", headers={"Allow": ", ".join(sorted(_API_METHODS))})
        base = self._registry.current.api_invoke_url
        if base is None:
            # The parameter's name goes to the log, not to a caller who has not been authenticated.
            note(request, backend_missing=self._registry.parameter_name(API_INVOKE_URL))
            return json_error(503, "The API is not available yet: it has not been registered with the entry.")
        return await self._forward(
            request,
            base + upstream_target,
            max_bytes=self._config.max_api_body_bytes,
            timeout_seconds=self._config.api_timeout_seconds,
            drop_request_headers=("Cookie",),
            what="API",
        )

    async def idp(self, request: web.Request, upstream_target: str) -> web.StreamResponse:
        """Allowed ``/idp/`` paths → the identity provider, path and query unchanged (interfaces/idp.md §4)."""
        if self._config.idp_origin is None:
            return json_error(503, "The identity provider address is not configured on the entry (ENTRY_IDP_ORIGIN).")
        # GET, POST and OPTIONS; DELETE for the three calls of the provider's account page and nowhere else.
        allowed = idp_methods(upstream_target)
        if request.method not in allowed:
            return json_error(405, "Method not allowed.", headers={"Allow": ", ".join(allowed)})
        body: bytes | None = None
        if request.method == "POST" and _is_registration(upstream_target):
            screened = await self._screen_registration(request)
            if isinstance(screened, web.Response):
                return screened
            body = screened
        return await self._forward(
            request,
            self._config.idp_origin + upstream_target,
            max_bytes=self._config.max_idp_body_bytes,
            timeout_seconds=self._config.idp_timeout_seconds,
            drop_request_headers=(),
            what="identity provider",
            body=body,
        )

    async def _screen_registration(self, request: web.Request) -> web.Response | bytes:
        """A submission of the registration form: the page that refuses it, or its body to forward unchanged.

        The source's own window is asked first, before a byte of the body is read, and every submission that
        fits it counts against that source - also one that is then refused for its content, so that trying
        names is bounded like applying. The window of all sources together counts only what is forwarded: a
        submission that is refused for its content takes nothing away from anybody else. The source is the
        peer of the connection; no header a client sends is read for it.
        """
        wait = self.registrations.admit(request.remote or "")
        if wait:
            note(request, registration="too_often")
            return applications.refusal_page(applications.Refusal(429, "too_often", retry_after=wait))
        limits = BodyLimits(
            max_bytes=self._config.max_idp_body_bytes,
            idle_seconds=self._config.body_idle_timeout_seconds,
            total_seconds=self._config.body_timeout_seconds,
            min_bytes_per_second=self._config.body_min_bytes_per_second,
            rate_grace_seconds=self._config.body_rate_grace_seconds,
        )
        try:
            body = await read_body(request, limits)
        except BodyTooLargeError:
            return json_error(413, "Request body too large.")
        except BodyTimeoutError:
            return body_timeout_response(request)
        refusal, locale = applications.screen(_stated_content_type(request.headers), body)
        if refusal is not None:
            note(request, registration=refusal.reason)
            return applications.refusal_page(refusal, locale)
        wait = self.registrations.admit_forward()
        if wait:
            note(request, registration="too_often_in_all")
            return applications.refusal_page(applications.Refusal(429, "too_often", retry_after=wait), locale)
        note(request, registration="forwarded")
        return body

    async def _forward(
        self,
        request: web.Request,
        url: str,
        *,
        max_bytes: int,
        timeout_seconds: float,
        drop_request_headers: tuple[str, ...],
        what: str,
        body: bytes | None = None,
    ) -> web.StreamResponse:
        headers = forwardable_request_headers(request.headers, drop=drop_request_headers)
        headers.update(
            forwarding_metadata(
                client_ip=request.remote or "",
                public_host=self._config.public_host,
                public_port=self._config.public_port,
            )
        )
        limits = BodyLimits(
            max_bytes=max_bytes,
            idle_seconds=self._config.body_idle_timeout_seconds,
            total_seconds=self._config.body_timeout_seconds,
            min_bytes_per_second=self._config.body_min_bytes_per_second,
            rate_grace_seconds=self._config.body_rate_grace_seconds,
        )
        try:
            length = declared_length(request)
            if length is not None and length > max_bytes:
                raise BodyTooLargeError
            data: object
            if body is not None:
                # Already read (and decided on) by the caller: sent on as it arrived.
                headers["Content-Length"] = str(len(body))
                data = body
            elif request.method in _BODYLESS_METHODS and not length and not request.can_read_body:
                data = None
            elif length is not None:
                # Known length: stream it through with the same Content-Length.
                headers["Content-Length"] = str(length)
                data = iter_body(request, limits)
            else:
                # Chunked upload: collect it (bounded) so the upstream gets a Content-Length.
                data = await read_body(request, limits)
        except BodyTooLargeError:
            return json_error(413, "Request body too large.")
        except BodyTimeoutError:
            return body_timeout_response(request)

        timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=5)
        try:
            async with self._session.request(
                request.method,
                URL(url, encoded=True),
                headers=headers,
                data=data,
                timeout=timeout,
                allow_redirects=False,
            ) as upstream:
                note(request, upstream_status=upstream.status)
                response_headers = forwardable_response_headers(upstream.headers)
                response_headers.setdefault("X-Content-Type-Options", "nosniff")
                return await relay(request, upstream, response_headers)
        except BodyTooLargeError:
            return json_error(413, "Request body too large.")
        except BodyTimeoutError:
            return body_timeout_response(request)
        except TimeoutError:
            return json_error(504, f"The {what} did not answer in time.")
        except aiohttp.ClientError as exc:
            if isinstance(exc.__cause__, BodyTimeoutError) or isinstance(exc.__context__, BodyTimeoutError):
                return body_timeout_response(request)
            if isinstance(exc.__cause__, BodyTooLargeError) or isinstance(exc.__context__, BodyTooLargeError):
                return json_error(413, "Request body too large.")
            note(request, upstream_error=type(exc).__name__)
            return json_error(502, f"The {what} could not be reached.")


def _stated_content_type(headers: Any) -> str:
    """The one Content-Type a request states; empty when it states none, or more than one.

    With two, which of them the provider goes by is its own business: a submission whose type cannot be
    read one way is not read at all.
    """
    stated = headers.getall("Content-Type", [])
    return stated[0] if len(stated) == 1 else ""


def _is_registration(upstream_target: str) -> bool:
    """Whether the target is where the provider's registration form is submitted, however it is spelled.

    The router has already refused what could name another path after decoding (encoded slashes and percent
    signs, dot segments, path parameters). What is left to tell apart is an escaped letter, which the provider
    decodes, and a trailing slash, which it ignores.
    """
    path = _normalized(upstream_target)
    return path == _REGISTRATION or path.startswith(_REGISTRATION + "/")


def _normalized(upstream_target: str) -> str:
    """The path of a target brought to one spelling: decoded, slashes not repeated, lower case.

    A trailing slash is left: the caller takes the path itself and everything under it.

    Wider than what the provider takes for the same path on purpose (it tells upper from lower case): a
    submission that is screened although the provider would not have found the form loses nothing, one that
    reaches the form unscreened is what this is here to prevent.
    """
    path = unquote(upstream_target.partition("?")[0], errors="replace")
    return re.sub(r"/{2,}", "/", path).lower()


_REGISTRATION = _normalized(REGISTRATION_PATH)
