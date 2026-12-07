"""Header handling shared by every route: what is never forwarded and what the entry adds."""

from __future__ import annotations

from collections.abc import Iterable

from multidict import CIMultiDict, CIMultiDictProxy

from . import FORWARDED_TOKEN_HEADER

# RFC 9110 §7.6.1 plus the headers a proxy recomputes itself.
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "expect",
        "host",
        "content-length",
    }
)

# Never accepted from a client: forwarding metadata the entry sets itself, the header that carries the verified
# token to a runtime, and the header that selects another private API behind the same VPC endpoint.
CLIENT_FORBIDDEN = frozenset(
    {
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-port",
        "x-forwarded-proto",
        "x-forwarded-prefix",
        "x-forwarded-server",
        "x-real-ip",
        "x-client-ip",
        "x-cluster-client-ip",
        "x-originating-ip",
        "true-client-ip",
        "via",
        # Headers some servers and frameworks let override the request line.
        "x-original-url",
        "x-original-host",
        "x-rewrite-url",
        "x-http-method",
        "x-http-method-override",
        "x-method-override",
        # AWS request-signing material is the entry's business, never a client's.
        "x-amz-security-token",
        "x-amz-date",
        "x-amz-content-sha256",
        "x-apigw-api-id",
        FORWARDED_TOKEN_HEADER.lower(),
    }
)

# Upstream response headers that only describe the software behind the entry.
RESPONSE_DROPPED = frozenset({"server", "x-powered-by", "via"})

REQUEST_ID_HEADER = "X-Coa-Entry-Request-Id"
SERVER_HEADER_VALUE = "coa-entry"

SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


def forwardable_request_headers(headers: CIMultiDictProxy[str], *, drop: Iterable[str] = ()) -> CIMultiDict[str]:
    """Copy of a client's headers without hop-by-hop, entry-owned and explicitly dropped names.

    Names listed in the client's ``Connection`` header are hop-by-hop as well and are removed.
    """
    excluded = set(HOP_BY_HOP) | set(CLIENT_FORBIDDEN) | {name.lower() for name in drop}
    for value in headers.getall("Connection", []):
        excluded.update(token.strip().lower() for token in value.split(",") if token.strip())
    result: CIMultiDict[str] = CIMultiDict()
    for name, value in headers.items():
        # "X_Forwarded_For" is read as "X-Forwarded-For" by servers that normalise underscores: compare both.
        lowered = name.lower()
        if lowered not in excluded and lowered.replace("_", "-") not in excluded:
            result.add(name, value)
    return result


def forwardable_response_headers(headers: CIMultiDictProxy[str]) -> CIMultiDict[str]:
    """Copy of an upstream response's headers without hop-by-hop ones (repeated headers such as Set-Cookie kept)."""
    excluded = (set(HOP_BY_HOP) - {"content-length"}) | set(RESPONSE_DROPPED)
    for value in headers.getall("Connection", []):
        excluded.update(token.strip().lower() for token in value.split(",") if token.strip())
    result: CIMultiDict[str] = CIMultiDict()
    for name, value in headers.items():
        if name.lower() not in excluded:
            result.add(name, value)
    return result


def forwarding_metadata(*, client_ip: str, public_host: str, public_port: int) -> dict[str, str]:
    """``X-Forwarded-*`` set by the entry (interfaces/idp.md §4). Client-supplied copies are dropped beforehand."""
    return {
        "X-Forwarded-For": client_ip,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": public_host,
        "X-Forwarded-Port": str(public_port),
    }
