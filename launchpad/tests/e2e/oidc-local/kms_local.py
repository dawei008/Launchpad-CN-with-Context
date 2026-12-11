#!/usr/bin/env python3
"""KMS on loopback for `delegation.py`: the hub's principal-token signing key, and SYMMETRIC
keys with a key policy, an encryption context and rotation — what the envelope of contract
amendment 20 needs (`backend/app/services/coa_data_seal.py`,
`coa/packages/mcp-server/src/coa_mcp/sealed_token.py`).

    DescribeKey / Sign / GetPublicKey   the hub's principal-token key (unchanged)
    Encrypt / Decrypt                   a symmetric key: the caller is named by the access
                                        key id of its SigV4 signature (`callers`), and the
                                        key's policy says which role may do which of the two,
                                        and only for the one use (`lp:use` of the context);
                                        the encryption context is authenticated (a changed
                                        one is `InvalidCiphertextException`); a Decrypt that
                                        names another key than the blob's is
                                        `IncorrectKeyException`; one that names NO key is
                                        answered with whatever key made the blob (as the real
                                        service does — which is why the data service names
                                        its key); a disabled key is `DisabledException`
    rotate(key)                         new key material under the same key id (what KMS's
                                        own rotation does): old ciphertexts still decrypt
    trail                               one entry per Encrypt / Decrypt — who, which key, the
                                        context, the outcome — as CloudTrail would hold it

A stand-in: it shows that the two products' code agree on the envelope and that the checks
are made; it says nothing about the real service's latency or quotas. Its ciphertext is
214 bytes longer than its plaintext, as the real service's was measured to be.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import threading
import time
import uuid
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

REGION = "cn-northwest-1"
ACCOUNT = "000000000000"
# what a real symmetric blob carries besides nonce, ciphertext and tag (key reference,
# versions): filled with the key id and padding so that sizes measured here are honest
_HEADER_BYTES = 186  # + nonce 12 + tag 16 = the 214 bytes measured on the real service
#: the one use a key's policy allows (`kms:EncryptionContext:lp:use`)
USE = "coa-user-token/1"


def _serve(handler: type[http.server.BaseHTTPRequestHandler]) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Kms:
    KEY_ID = "11111111-2222-4333-8444-555555555555"  # the hub's signing key

    def __init__(self) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        self._digest_signer = lambda digest: key.sign(
            digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        self.public_key = key.public_key()
        spki = self.public_key.public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.callers: dict[str, str] = {}  # access key id -> role ARN
        self.keys: dict[str, dict[str, Any]] = {}  # key id -> materials, policy, enabled
        self.trail: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        kms = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                action = self.headers.get("X-Amz-Target", "").rsplit(".", 1)[-1]
                access_key = str(self.headers.get("Authorization", "")).partition(
                    "Credential=")[2].partition("/")[0]
                if action == "DescribeKey":
                    answer: dict[str, Any] = {"KeyMetadata": {
                        "KeyId": kms.KEY_ID, "KeySpec": "ECC_NIST_P256",
                        "KeyUsage": "SIGN_VERIFY", "Enabled": True}}
                elif action == "Sign":
                    signature = key.sign(base64.b64decode(body["Message"]),
                                         ec.ECDSA(utils.Prehashed(hashes.SHA256())))
                    answer = {"KeyId": kms.KEY_ID, "SigningAlgorithm": "ECDSA_SHA_256",
                              "Signature": base64.b64encode(signature).decode()}
                elif action == "GetPublicKey":
                    answer = {"KeyId": kms.KEY_ID, "PublicKey": base64.b64encode(spki).decode()}
                elif action in ("Encrypt", "Decrypt"):
                    answer = kms.crypt(action, kms.callers.get(access_key, ""), body)
                else:
                    answer = {"__type": "UnsupportedOperationException"}
                raw = json.dumps(answer).encode()
                self.send_response(400 if "__type" in answer else 200)
                self.send_header("Content-Type", "application/x-amz-json-1.1")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = _serve(Handler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"

    def signed(self, claims: dict[str, Any]) -> str:
        from app.policy.contracts import codec

        return codec.encode_token(claims, kid=self.KEY_ID, signer=self._digest_signer)

    # ── symmetric keys ────────────────────────────────────────────────────────────

    def create_key(self, *, encrypt: set[str], decrypt: set[str]) -> str:
        """A symmetric key whose policy lets the roles in `encrypt` / `decrypt` do that and
        nobody anything else. Returns its ARN."""
        key_id = str(uuid.uuid4())
        with self._lock:
            self.keys[key_id] = {"materials": [os.urandom(32)], "enabled": True,
                                 "encrypt": set(encrypt), "decrypt": set(decrypt)}
        return f"arn:aws-cn:kms:{REGION}:{ACCOUNT}:key/{key_id}"

    def rotate(self, arn: str) -> int:
        """New key material under the same key id; returns how many the key now has."""
        with self._lock:
            held = self.keys[arn.rsplit("/", 1)[1]]
            held["materials"].append(os.urandom(32))
            return len(held["materials"])

    def set_enabled(self, arn: str, enabled: bool) -> None:
        with self._lock:
            self.keys[arn.rsplit("/", 1)[1]]["enabled"] = enabled

    def crypt(self, action: str, caller: str, body: dict[str, Any]) -> dict[str, Any]:
        context = body.get("EncryptionContext") or {}
        aad = json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
        named = str(body.get("KeyId") or "").rsplit("/", 1)[-1]
        entry: dict[str, Any] = {"at": time.time(), "action": action, "caller": caller,
                                 "key": named, "context": dict(context)}

        def end(outcome: str, answer: dict[str, Any]) -> dict[str, Any]:
            entry["outcome"] = outcome
            with self._lock:
                self.trail.append(entry)
            return answer

        def error(kind: str) -> dict[str, Any]:
            return end(kind, {"__type": kind, "message": kind})

        if action == "Encrypt":
            held = self.keys.get(named)
            if held is None:
                return error("NotFoundException")
            if caller not in held["encrypt"] or context.get("lp:use") != USE:
                return error("AccessDeniedException")
            if not held["enabled"]:
                return error("DisabledException")
            plaintext = base64.b64decode(body["Plaintext"])
            if not 0 < len(plaintext) <= 4096:
                return error("ValidationException")
            version = len(held["materials"]) - 1
            nonce = os.urandom(12)
            head = (uuid.UUID(named).bytes + bytes([version])).ljust(_HEADER_BYTES, b"\0")
            blob = head + nonce + AESGCM(held["materials"][version]).encrypt(nonce, plaintext, aad)
            entry["material"] = version
            return end("ok", {"KeyId": body["KeyId"],
                              "CiphertextBlob": base64.b64encode(blob).decode(),
                              "EncryptionAlgorithm": "SYMMETRIC_DEFAULT"})
        blob = base64.b64decode(body.get("CiphertextBlob") or "")
        if len(blob) < _HEADER_BYTES + 12 + 16:
            return error("InvalidCiphertextException")
        key_id = str(uuid.UUID(bytes=blob[:16]))
        held = self.keys.get(key_id)
        entry["key"] = key_id
        if held is None:
            return error("InvalidCiphertextException")
        if named and named != key_id:
            entry["key"] = named
            return error("IncorrectKeyException")
        if caller not in held["decrypt"] or context.get("lp:use") != USE:
            return error("AccessDeniedException")
        if not held["enabled"]:
            return error("DisabledException")
        version = blob[16]
        if version >= len(held["materials"]):
            return error("InvalidCiphertextException")
        try:
            plaintext = AESGCM(held["materials"][version]).decrypt(
                blob[_HEADER_BYTES:_HEADER_BYTES + 12], blob[_HEADER_BYTES + 12:], aad)
        except Exception:  # noqa: BLE001 — another context, altered bytes
            return error("InvalidCiphertextException")
        entry["material"] = version
        return end("ok", {"KeyId": f"arn:aws-cn:kms:{REGION}:{ACCOUNT}:key/{key_id}",
                          "Plaintext": base64.b64encode(plaintext).decode(),
                          "EncryptionAlgorithm": "SYMMETRIC_DEFAULT"})
