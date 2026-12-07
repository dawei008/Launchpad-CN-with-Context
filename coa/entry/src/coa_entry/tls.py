"""TLS for the listener: the entry's certificate and key, from Secrets Manager or from local files."""

from __future__ import annotations

import json
import os
import ssl
import tempfile

from .config import EntryConfig

MINIMUM_TLS_VERSION = ssl.TLSVersion.TLSv1_2
TLS12_CIPHERS = "ECDHE+AESGCM:ECDHE+CHACHA20"


def _context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = MINIMUM_TLS_VERSION
    # TLS 1.2 with forward secrecy and authenticated encryption only (TLS 1.3 suites are not affected by this).
    context.set_ciphers(TLS12_CIPHERS)
    return context


def context_from_pem(certificate_pem: str, private_key_pem: str) -> ssl.SSLContext:
    """Server context from PEM text. The key touches a file only for the duration of the load.

    OpenSSL loads certificate chains from files. The memory-backed ``/dev/shm`` is preferred so the key never
    reaches a disk; where it is not writable the task's own temporary directory is used.
    """
    context = _context()
    pem = certificate_pem.strip() + "\n" + private_key_pem.strip() + "\n"
    last_error: OSError | None = None
    for directory in ("/dev/shm", None):  # noqa: S108 - memory-backed, private to the task
        try:
            descriptor, name = tempfile.mkstemp(dir=directory)
        except OSError as exc:
            last_error = exc
            continue
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w") as handle:
                handle.write(pem)
            context.load_cert_chain(name)
        finally:
            os.unlink(name)
        return context
    raise RuntimeError("no writable location to load the TLS key from") from last_error


def load_tls_context(config: EntryConfig) -> ssl.SSLContext | None:
    """The listener's TLS context, or ``None`` when plaintext was explicitly allowed (tests only)."""
    if config.tls_cert_file and config.tls_key_file:
        context = _context()
        context.load_cert_chain(config.tls_cert_file, config.tls_key_file)
        return context
    if config.tls_secret_arn:
        import boto3  # imported here so tests and tools need no AWS configuration

        client = boto3.client("secretsmanager", region_name=config.region)
        secret = json.loads(client.get_secret_value(SecretId=config.tls_secret_arn)["SecretString"])
        return context_from_pem(secret["certificate"], secret["privateKey"])
    return None
