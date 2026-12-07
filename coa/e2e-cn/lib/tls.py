"""Certificate handling shared by the browser and the Python HTTP clients.

strict  the system trust store (CloudFront reference deployment)
ignore  no verification (first look at a self-signed entry; evidence says so)
ca      trust exactly the given CA file. Python clients verify against it. Chromium has
        no per-run CA option, so the server certificate is first verified against the CA
        here (chain + IP/host name), and Chromium is then told to accept that one public
        key only (--ignore-certificate-errors-spki-list). Any other certificate still fails.
"""

from __future__ import annotations

import base64
import hashlib
import socket
import ssl
from urllib.parse import urlsplit


def _host_port(base_url: str) -> tuple[str, int]:
    u = urlsplit(base_url)
    return u.hostname, u.port or (443 if u.scheme == "https" else 80)


def verify_with_ca(base_url: str, ca_file: str) -> dict:
    """TLS handshake verified against ca_file only. Returns facts for the evidence."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    host, port = _host_port(base_url)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=ca_file)  # only this CA, not the system store
    # wrap_socket raises on a chain or name mismatch
    with socket.create_connection((host, port), timeout=20) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
        der = s.getpeercert(binary_form=True)
        version = s.version()
    cert = x509.load_der_x509_certificate(der)
    spki = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    try:
        san = [str(g.value) for g in cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value]
    except x509.ExtensionNotFound:
        san = []
    return {
        "verified_against_ca": True,
        "tls_version": version,
        "subject": cert.subject.rfc4514_string(),
        "issuer": cert.issuer.rfc4514_string(),
        "san": san,
        "not_after": cert.not_valid_after_utc.isoformat(),
        "sha256_fingerprint": hashlib.sha256(der).hexdigest(),
        "spki_sha256_b64": base64.b64encode(hashlib.sha256(spki).digest()).decode(),
    }


def httpx_verify(cfg):
    """Value for httpx's verify=."""
    if cfg.tls == "ignore":
        return False
    if cfg.tls == "ca":
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=cfg.ca_file)
        return ctx
    return True
