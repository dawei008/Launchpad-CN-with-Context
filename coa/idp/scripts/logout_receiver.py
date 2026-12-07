# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Stand-in for the Launchpad console's back-channel logout endpoint, for the local gate only.

Listens on https with a certificate signed by the gate's CA, at the address the initializer
registers on the ``launchpad-web`` client, and takes the logout token the identity provider
posts when a user's session ends (OIDC Back-Channel Logout 1.0). The token is checked the
way the console's back end checks it: RS256 signature against the realm's keys (fetched
through the entry stand-in, with the CA), issuer, audience, a recent ``iat``, a ``jti``,
the back-channel logout event, a ``sub`` or a ``sid``, and no ``nonce``.

One JSON line per request goes to the record file: whether it was accepted, why not, and
the claims that name the user and the session. The token itself is never written.
Not for deployment.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import ssl
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import jwt  # type: ignore[import-not-found, unused-ignore]

LOGOUT_PATH = "/api/auth/oidc/backchannel-logout"
BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
MAX_AGE_S = 120
LEEWAY_S = 30


class Refused(ValueError):
    """The posted token is not a logout token this endpoint accepts."""


def validate_logout_token(token: str, *, issuer: str, audience: str, keys: dict[str, Any]) -> dict[str, Any]:
    """The claims of an acceptable logout token; raises :class:`Refused` otherwise."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise Refused(f"not a JWT: {exc}") from None
    if header.get("alg") != "RS256":
        raise Refused(f"algorithm {header.get('alg')!r}")
    key = keys.get(str(header.get("kid")))
    if key is None:
        raise Refused("signed with a key the realm does not publish")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=issuer,
            audience=audience,
            leeway=LEEWAY_S,
            options={"require": ["iat", "iss", "aud", "jti"]},
        )
    except jwt.PyJWTError as exc:
        raise Refused(str(exc)) from None
    events = claims.get("events")
    if not isinstance(events, dict) or BACKCHANNEL_LOGOUT_EVENT not in events:
        raise Refused("no back-channel logout event")
    if "nonce" in claims:
        raise Refused("carries a nonce: an ID token, not a logout token")
    subject, session = claims.get("sub"), claims.get("sid")
    if not (isinstance(subject, str) and subject) and not (isinstance(session, str) and session):
        raise Refused("names no subject and no session")
    if time.time() - float(claims["iat"]) > MAX_AGE_S + LEEWAY_S:
        raise Refused("too old")
    return claims


def make_handler(args: argparse.Namespace) -> type:
    context = ssl.create_default_context(cafile=args.ca_file)
    record = Path(args.record)

    def realm_keys() -> dict[str, Any]:
        # The realm's keys, as the console fetches them: over https through the entry, verified with the CA.
        with urllib.request.urlopen(args.jwks_url, timeout=10, context=context) as response:  # noqa: S310  # nosec B310
            document = json.loads(response.read())
        return {str(k["kid"]): jwt.PyJWK(k).key for k in document.get("keys", []) if k.get("use", "sig") == "sig"}

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self, status: int, body: dict[str, Any]) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:  # noqa: N802
            if self.path != LOGOUT_PATH:
                self._answer(404, {"ok": False})
                return
            length = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
            token = (form.get("logout_token") or [""])[0]
            entry: dict[str, Any] = {"at": time.time(), "accepted": False}
            try:
                claims = validate_logout_token(token, issuer=args.issuer, audience=args.audience, keys=realm_keys())
            except Refused as exc:
                entry["reason"] = str(exc)
            except OSError as exc:
                entry["reason"] = f"could not fetch the realm's keys: {exc}"
            else:
                entry.update(
                    accepted=True,
                    sub=claims.get("sub"),
                    sid=claims.get("sid"),
                    aud=claims.get("aud"),
                    iss=claims.get("iss"),
                    events=sorted(claims.get("events") or {}),
                )
            with record.open("a") as handle:
                handle.write(json.dumps(entry) + "\n")
            self._answer(200 if entry["accepted"] else 400, {"ok": bool(entry["accepted"])})

        def do_GET(self) -> None:  # noqa: N802
            self._answer(404, {"ok": False})

        def log_message(self, *args: Any) -> None:
            return

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--ca-file", required=True, help="CA that signed the entry stand-in's certificate")
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--jwks-url", required=True)
    parser.add_argument("--audience", required=True, help="client id of the login client")
    parser.add_argument("--record", required=True, help="file that gets one JSON line per request")
    args = parser.parse_args()
    # Started in the background by run_local.sh: do not keep an inherited lock descriptor open.
    os.closerange(3, 256)

    server = http.server.ThreadingHTTPServer((args.listen_host, args.listen_port), make_handler(args))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=args.cert, keyfile=args.key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
