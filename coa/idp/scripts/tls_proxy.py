# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Stand-in for the entry service, for the local identity-provider gate only.

Terminates TLS with the gate's self-signed certificate and forwards ``/idp/...``
to Keycloak unchanged, setting the forwarding headers the way
``docs/cn/interfaces/idp.md`` asks the real entry service to: only the shared realm
and the static resources are forwarded, with the methods the entry lets through
(``allowed_methods``). Every other path
under ``/idp`` is refused, and everything outside ``/idp`` gets a small stub so
that redirects to the SPA resolve. Not for deployment.
"""

from __future__ import annotations

import argparse
import http.client
import http.server
import os
import re
import ssl
import urllib.parse

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
# Headers a client must not be able to inject (interfaces/idp.md, "Forwarding").
OVERWRITTEN = {"forwarded", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "x-forwarded-port"}


# The one realm of the environment (idp_init.REALM; a contract test in entry/tests holds them equal).
REALM = "platform"
FORWARDED_PREFIXES = (f"/idp/realms/{REALM}/", "/idp/resources/")


def forwardable(target: str, prefixes: tuple[str, ...]) -> bool:
    """Whether a request target may be forwarded to the identity provider.

    The rule interfaces/idp.md gives the entry service: decide on the decoded,
    normalized path, and refuse outright anything that needed normalizing — encoded
    slashes or backslashes, dot-segments (also percent-encoded, also double-encoded),
    empty segments, path parameters (``;``). What is left must start with an allowed
    prefix, compared case-sensitively.
    """
    path = target.split("?", 1)[0].split("#", 1)[0]
    lowered = path.lower()
    if "%2f" in lowered or "%5c" in lowered or "\\" in path or ";" in path:
        return False
    decoded = urllib.parse.unquote(path)
    if "%" in decoded or "\\" in decoded or "//" in decoded:
        return False
    if any(segment in (".", "..") for segment in decoded.split("/")):
        return False
    return decoded.startswith(prefixes)


# Methods (interfaces/idp.md, "Forwarding"): GET, POST and OPTIONS everywhere; DELETE only where the
# provider's account page sends it - signing one device out, all devices, one application's sessions.
METHODS = ("GET", "POST", "OPTIONS")
_ID = r"[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,127}"
_ACCOUNT = re.escape(f"/idp/realms/{REALM}/account")
ACCOUNT_DELETES = re.compile(rf"{_ACCOUNT}/(?:sessions(?:/{_ID})?|applications/{_ID}/sessions)")


def allowed_methods(target: str) -> tuple[str, ...]:
    """The methods forwarded for a request target (path and query): DELETE only for the three calls, without a query."""
    return (*METHODS, "DELETE") if ACCOUNT_DELETES.fullmatch(target) else METHODS


def make_handler(upstream: urllib.parse.SplitResult, public_host: str, public_port: int) -> type:
    forwarded_prefixes = FORWARDED_PREFIXES

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _stub(self) -> None:
            body = b"entry stub\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _refuse(self) -> None:
            body = b"refused by the entry stand-in: not a forwarded path\n"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _method_not_allowed(self, allowed: tuple[str, ...]) -> None:
            body = b"refused by the entry stand-in: method not allowed\n"
            self.send_response(405)
            self.send_header("Allow", ", ".join(allowed))
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _forward(self) -> None:
            # Only what browsers need (interfaces/idp.md, "Forwarding"): the shared realm and
            # static resources, decided on the normalized path. The admin API, the master
            # realm and anything else under /idp stay unreachable from outside, and a
            # path that is not already normal is refused here rather than passed on.
            if not forwardable(self.path, forwarded_prefixes):
                if forwardable(self.path, ("/",)) and not self.path.lower().startswith("/idp"):
                    self._stub()
                else:
                    self._refuse()
                return
            allowed = allowed_methods(self.path)
            if self.command not in allowed:
                self._method_not_allowed(allowed)
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            headers = {
                k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP and k.lower() not in OVERWRITTEN
            }
            headers["Host"] = f"{public_host}:{public_port}"
            headers["X-Forwarded-For"] = self.client_address[0]
            headers["X-Forwarded-Proto"] = "https"
            headers["X-Forwarded-Host"] = f"{public_host}:{public_port}"
            headers["X-Forwarded-Port"] = str(public_port)
            conn = http.client.HTTPConnection(upstream.hostname or "127.0.0.1", upstream.port or 80, timeout=60)
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                resp = conn.getresponse()
                payload = resp.read()
                self.send_response(resp.status)
                for key, value in resp.getheaders():
                    if key.lower() in HOP_BY_HOP or key.lower() == "content-length":
                        continue
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            finally:
                conn.close()

        do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_HEAD = do_PATCH = _forward  # noqa: N815

        def log_message(self, *args: object) -> None:
            return

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--upstream", required=True, help="http://host:port of Keycloak")
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    args = parser.parse_args()
    # Started in the background by run_local.sh, possibly under `flock`: do not keep the
    # caller's lock (or any other inherited descriptor) open for as long as this runs.
    os.closerange(3, 256)

    server = http.server.ThreadingHTTPServer(
        (args.listen_host, args.listen_port),
        make_handler(urllib.parse.urlsplit(args.upstream), args.listen_host, args.listen_port),
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=args.cert, keyfile=args.key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
