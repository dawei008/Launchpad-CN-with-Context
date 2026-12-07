# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Trust for an identity provider whose certificate is not publicly trusted.

A deployment without a DNS name serves its identity provider behind a certificate
signed by its own CA. Every server-side verifier (the API authorizer, the MCP
server, the serve runtime) fetches the provider's discovery document and JWKS over
HTTPS and must trust that CA — for those two requests and for nothing else.

One way to supply the CA, the same for every caller::

    from coa_common.auth import build_token_authorizer, resolve_oidc_ca_bundle

    authorizer = build_token_authorizer(
        issuer=...,
        region=...,
        client_id=...,
        jwks_uri=... or None,
        ca_bundle=resolve_oidc_ca_bundle(),
    )

``resolve_oidc_ca_bundle()`` reads, in this order:

``COA_OIDC_CA_BUNDLE_PEM``
    The CA certificate(s) as PEM text. Infrastructure resolves it from the SSM
    parameter that holds the deployment's CA certificate. A value whose line breaks
    arrived as a backslash followed by ``n`` is accepted.
``COA_OIDC_CA_BUNDLE_FILE``
    Path of a PEM file, for runtimes that mount or download the certificate.

With neither set it returns ``None`` and the verifier behaves exactly as it does
without this module: the default public trust store, no ``verify`` argument.

The returned bundle holds the public roots **and** the supplied CA, so one
verifier can reach a publicly trusted JWKS URI and a privately signed issuer.
Only certificates belong in these variables; a private key is refused.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

from requests.utils import DEFAULT_CA_BUNDLE_PATH

ENV_CA_BUNDLE_PEM = "COA_OIDC_CA_BUNDLE_PEM"
ENV_CA_BUNDLE_FILE = "COA_OIDC_CA_BUNDLE_FILE"

# digest of the supplied PEM -> path of the combined bundle written for it.
_bundles: dict[str, str] = {}
_bundles_lock = threading.Lock()


def resolve_oidc_ca_bundle(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the CA bundle path for identity-provider requests, or ``None``.

    Args:
        environ: Environment to read; defaults to ``os.environ``.

    Returns:
        Path of a PEM file with the public roots plus the configured CA, suitable
        for ``build_token_authorizer(ca_bundle=...)``. ``None`` when no CA is
        configured.

    Raises:
        ValueError: A variable is set but does not hold a usable certificate (empty
            after trimming, not PEM, an unreadable file, or it contains a private
            key). Raised rather than ignored: silently falling back to the public
            roots would surface later as an unexplained TLS failure.
    """
    env = os.environ if environ is None else environ
    pem = env.get(ENV_CA_BUNDLE_PEM, "")
    if pem.strip():
        return _combined_bundle(_normalize_pem(pem), source=ENV_CA_BUNDLE_PEM)
    file_path = env.get(ENV_CA_BUNDLE_FILE, "").strip()
    if file_path:
        try:
            content = Path(file_path).read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"{ENV_CA_BUNDLE_FILE}: cannot read {file_path!r}: {exc}") from exc
        return _combined_bundle(_normalize_pem(content), source=ENV_CA_BUNDLE_FILE)
    return None


def _normalize_pem(pem: str) -> str:
    # Some configuration stores flatten a multi-line value to literal "\n".
    if "\\n" in pem and "\n" not in pem.strip():
        pem = pem.replace("\\n", "\n")
    return pem.strip() + "\n"


def _combined_bundle(pem: str, *, source: str) -> str:
    # The value is never echoed: it may be a private key pasted by mistake.
    if "PRIVATE KEY" in pem:
        raise ValueError(f"{source} contains a private key; supply the CA certificate only")
    # Imported here so that importing coa_common.auth costs nothing extra when no CA is configured.
    from cryptography import x509  # noqa: PLC0415

    try:
        certificates = x509.load_pem_x509_certificates(pem.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError(f"{source} does not contain a PEM certificate") from exc
    if not certificates:
        raise ValueError(f"{source} does not contain a PEM certificate")

    digest = hashlib.sha256(pem.encode("ascii")).hexdigest()
    with _bundles_lock:
        cached = _bundles.get(digest)
        if cached and Path(cached).is_file():
            return cached
        public_roots = Path(DEFAULT_CA_BUNDLE_PATH).read_text(encoding="ascii")
        # mkstemp: an unpredictable name with mode 0600, so another local user cannot
        # pre-create or swap the file this process will trust.
        fd, path = tempfile.mkstemp(prefix="coa-oidc-ca-", suffix=".pem")
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(public_roots.rstrip("\n") + "\n" + pem)
        _bundles[digest] = path
        return path
