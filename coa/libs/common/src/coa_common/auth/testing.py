# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Test helper: a throwaway OIDC provider on https://127.0.0.1:<port>/idp/realms/coa.

Imported only from unit tests (libs/common and the packages that verify tokens),
like ``coa_common.testing``; nothing at runtime uses it.

Real TLS with a certificate signed by a private CA created on the spot, so the
tests exercise certificate verification itself instead of a mocked ``requests``.
The issuer has the shape the China deployment uses: an IP literal, a port and a
path. Serves the discovery document, the JWKS and a ``userinfo`` endpoint that answers
as Keycloak does for a token whose account was disabled or whose session has ended, and
counts requests per path.
"""

from __future__ import annotations

import datetime
import http.server
import ipaddress
import json
import ssl
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

ISSUER_PATH = "/idp/realms/coa"
JWKS_PATH = f"{ISSUER_PATH}/protocol/openid-connect/certs"
USERINFO_PATH = f"{ISSUER_PATH}/protocol/openid-connect/userinfo"
USERINFO_ELSEWHERE_PATH = "/elsewhere/userinfo"
# The same ``userinfo`` at an address that is not derived from the issuer: where another identity
# provider would put it. A verifier is given the address; none may build it from the issuer.
USERINFO_OTHER_PATH = "/connect/userinfo"
KID = "self-signed-idp-key-1"
# A user's access token handed on by the console (``SelfSignedIdp.delegated_token``).
DELEGATED_AUDIENCE = "coa-mcp-delegated"
DELEGATING_CLIENT = "launchpad-web"
DELEGATED_SUBJECT = "3f0c2b7e-6f1d-4a57-9f0e-0f6f0c1d2e3a"
DELEGATED_EMAIL = "analyst@example.com"


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def make_ca(common_name: str = "coa test CA") -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
    """Create a self-signed CA certificate and its key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(_name(common_name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def pem(cert: x509.Certificate) -> str:
    """PEM text of a certificate."""
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


class SelfSignedIdp:
    """HTTPS server on 127.0.0.1 with a leaf certificate (IP SAN) signed by ``ca_cert``."""

    def __init__(self, tmp_path: Path) -> None:
        """Create the CA, the leaf certificate and the signing key; start serving."""
        self.ca_key, self.ca_cert = make_ca()
        self.ca_pem = pem(self.ca_cert)
        self.requests: Counter[str] = Counter()
        # Subjects whose tokens ``userinfo`` no longer stands behind (401), and a status
        # to answer every ``userinfo`` request with instead (an outage, say).
        self.inactive_subjects: set[str] = set()
        self.userinfo_status: int | None = None
        self.userinfo_subject: str | None = None
        # Answer ``userinfo`` with a redirect to ``USERINFO_ELSEWHERE_PATH``, which says "good" to
        # whatever arrives there and records the bearer value it was sent.
        self.userinfo_redirects = False
        self.elsewhere_received: list[str] = []
        self._signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.UTC)
        leaf = (
            x509.CertificateBuilder()
            .subject_name(_name("127.0.0.1"))
            .issuer_name(self.ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False
            )
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.ca_key.public_key()), critical=False)
            .sign(self.ca_key, hashes.SHA256())
        )
        cert_file = tmp_path / "leaf.pem"
        key_file = tmp_path / "leaf.key"
        cert_file.write_text(pem(leaf))
        key_file.write_bytes(
            leaf_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )

        idp = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                idp.requests[self.path] += 1
                if self.path == f"{ISSUER_PATH}/.well-known/openid-configuration":
                    body: dict[str, Any] = {"issuer": idp.issuer, "jwks_uri": idp.jwks_uri}
                elif self.path == JWKS_PATH:
                    body = {"keys": [idp.jwk]}
                elif self.path == USERINFO_PATH and idp.userinfo_redirects:
                    self.send_response(307)
                    self.send_header("Location", f"https://127.0.0.1:{idp.port}{USERINFO_ELSEWHERE_PATH}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                elif self.path == USERINFO_ELSEWHERE_PATH:
                    bearer = self.headers.get("Authorization", "")
                    idp.elsewhere_received.append(bearer)
                    subject = jwt.decode(bearer.removeprefix("Bearer "), options={"verify_signature": False})["sub"]
                    body = {"sub": subject}
                elif self.path in (USERINFO_PATH, USERINFO_OTHER_PATH):
                    answer = idp.userinfo(self.headers.get("Authorization", ""))
                    if isinstance(answer, int):
                        self.send_response(answer)
                        self.send_header("Content-Length", "0")
                        if answer == 401:
                            self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
                        self.end_headers()
                        return
                    body = answer
                else:
                    self.send_error(404)
                    return
                payload = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def issuer(self) -> str:
        """Issuer with an IP literal, a port and a path; no trailing slash."""
        return f"https://127.0.0.1:{self.port}{ISSUER_PATH}"

    @property
    def jwks_uri(self) -> str:
        """The JWKS endpoint."""
        return f"https://127.0.0.1:{self.port}{JWKS_PATH}"

    @property
    def discovery_requests(self) -> int:
        """How many times the discovery document was fetched."""
        return self.requests[f"{ISSUER_PATH}/.well-known/openid-configuration"]

    @property
    def jwk(self) -> dict[str, str]:
        """The public signing key as a JWK."""
        numbers = self._signing_key.public_key().public_numbers()

        def b64(value: int, length: int) -> str:
            return jwt.utils.base64url_encode(value.to_bytes(length, "big")).decode()

        return {
            "kty": "RSA",
            "kid": KID,
            "use": "sig",
            "alg": "RS256",
            "n": b64(numbers.n, 256),
            "e": b64(numbers.e, 3),
        }

    @property
    def userinfo_url(self) -> str:
        """The ``userinfo`` endpoint."""
        return f"https://127.0.0.1:{self.port}{USERINFO_PATH}"

    @property
    def userinfo_other_url(self) -> str:
        """The same endpoint at an address that has nothing of the issuer's in it."""
        return f"https://127.0.0.1:{self.port}{USERINFO_OTHER_PATH}"

    @property
    def userinfo_requests(self) -> int:
        """How many times ``userinfo`` was asked."""
        return self.requests[USERINFO_PATH]

    @property
    def public_key_pem(self) -> bytes:
        """The signing key's public half, as the PEM an algorithm-confusion attempt would use as a secret."""
        return self._signing_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def userinfo(self, authorization: str) -> dict[str, Any] | int:
        """What ``userinfo`` answers for a bearer token: the subject's claims, or an HTTP status.

        The signature is verified, as the real endpoint does; a subject in
        ``inactive_subjects`` gets 401, the answer for a disabled account or an ended session.
        """
        if self.userinfo_status is not None:
            return self.userinfo_status
        try:
            claims = jwt.decode(
                authorization.removeprefix("Bearer "),
                self._signing_key.public_key(),
                algorithms=["RS256"],
                options={"verify_aud": False},
            )
        except jwt.PyJWTError:
            return 401
        if claims.get("sub") in self.inactive_subjects:
            return 401
        return {"sub": self.userinfo_subject or claims.get("sub"), "email": claims.get("email")}

    def token_signed_by_another_key(self, **claims: Any) -> str:
        """A token that names this provider's key id but was signed with a key it never had."""
        stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return jwt.encode({"iss": self.issuer, **claims}, stranger, algorithm="RS256", headers={"kid": KID})

    def delegated_token(self, **overrides: Any) -> str:
        """An access token as a login client's refresh grant returns it, for a user handed on to COA.

        Fifteen minutes, the delegated audience, the login client as authorized party, the
        user's e-mail and groups. An override of ``None`` leaves that claim out.
        """
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": DELEGATED_AUDIENCE,
            "azp": DELEGATING_CLIENT,
            "typ": "Bearer",
            "sub": DELEGATED_SUBJECT,
            "email": DELEGATED_EMAIL,
            "groups": ["launchpad-users"],
            "scope": "openid profile email",
            "iat": now,
            "exp": now + 900,
        }
        claims.update(overrides)
        claims = {name: value for name, value in claims.items() if value is not None}
        return jwt.encode(claims, self._signing_key, algorithm="RS256", headers={"kid": KID})

    def token(self, **overrides: Any) -> str:
        """An RS256 ID token for ``admin@example.com`` in group ``Admin``."""
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": "coa-web",
            "sub": "user-1",
            "email": "admin@example.com",
            "groups": ["Admin"],
            "exp": int(time.time()) + 600,
        }
        claims.update(overrides)
        return jwt.encode(claims, self._signing_key, algorithm="RS256", headers={"kid": KID})

    def close(self) -> None:
        """Stop the server."""
        self._server.shutdown()
        self._server.server_close()
