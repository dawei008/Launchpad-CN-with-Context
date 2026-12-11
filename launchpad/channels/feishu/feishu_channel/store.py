"""What the process keeps between messages (SQLite, in its own state directory).

* a bound sender's access credential — encrypted with a key derived from the channel key,
  which is not in this file or directory;
* a binding request under way (its device code, encrypted likewise);
* the ids of the messages already taken, kept longer than the platform re-pushes an
  event, so that a message is answered once whatever is delivered again.

Losing the file loses nothing that is not also in Launchpad's ledger: everybody binds
again.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

# the platform re-pushes an unanswered event after 15 s, 5 min, 1 h and 6 h
SEEN_SECONDS = 8 * 3600


class Store:
    def __init__(self, path: Path, channel_key: str, *, clock=time.time) -> None:
        self.path, self.clock = path, clock
        self.cipher = Fernet(base64.urlsafe_b64encode(
            hashlib.sha256(b"feishu-channel-store|" + channel_key.encode()).digest()))
        self.lock = threading.Lock()
        with self._db() as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS bindings (subject TEXT PRIMARY KEY, sealed TEXT, "
                "credential_id TEXT, username TEXT, expires_at TEXT, session_id TEXT);"
                "CREATE TABLE IF NOT EXISTS pending (subject TEXT PRIMARY KEY, sealed TEXT, "
                "code TEXT, expires REAL, page TEXT);"
                "CREATE TABLE IF NOT EXISTS seen (message_id TEXT PRIMARY KEY, at REAL);")
        os.chmod(path, 0o600)

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def _open(self, sealed: str) -> str | None:
        try:
            return self.cipher.decrypt(sealed.encode()).decode()
        except InvalidToken:   # sealed under another channel key: not ours any more
            return None

    def first_time(self, message_id: str) -> bool:
        """Record a message id; True the first time it is seen. The record is written
        BEFORE the message is handled: one delivered again is never handled twice."""
        now = self.clock()
        with self.lock, self._db() as db:
            db.execute("DELETE FROM seen WHERE at < ?", (now - SEEN_SECONDS,))
            try:
                db.execute("INSERT INTO seen VALUES (?, ?)", (message_id, now))
            except sqlite3.IntegrityError:
                return False
        return True

    def binding(self, subject: str) -> dict[str, Any] | None:
        with self.lock, self._db() as db:
            row = db.execute("SELECT sealed, credential_id, username, expires_at, session_id "
                             "FROM bindings WHERE subject = ?", (subject,)).fetchone()
        credential = self._open(row[0]) if row else None
        if row is None or credential is None:
            return None
        return {"credential": credential, "credential_id": row[1], "username": row[2],
                "expires_at": row[3], "session_id": row[4]}

    def bind(self, subject: str, credential: str, answer: dict[str, Any]) -> None:
        with self.lock, self._db() as db:
            db.execute("INSERT OR REPLACE INTO bindings VALUES (?, ?, ?, ?, ?, NULL)",
                       (subject, self.cipher.encrypt(credential.encode()).decode(),
                        answer.get("credential_id"), answer.get("username"),
                        answer.get("expires_at")))
            db.execute("DELETE FROM pending WHERE subject = ?", (subject,))

    def set_session(self, subject: str, session_id: str | None) -> None:
        with self.lock, self._db() as db:
            db.execute("UPDATE bindings SET session_id = ? WHERE subject = ?",
                       (session_id, subject))

    def forget(self, subject: str) -> None:
        with self.lock, self._db() as db:
            db.execute("DELETE FROM bindings WHERE subject = ?", (subject,))

    def pending(self, subject: str) -> dict[str, Any] | None:
        with self.lock, self._db() as db:
            row = db.execute("SELECT sealed, code, expires, page FROM pending "
                             "WHERE subject = ?", (subject,)).fetchone()
            if row is not None and row[2] <= self.clock():
                db.execute("DELETE FROM pending WHERE subject = ?", (subject,))
                row = None
        device_code = self._open(row[0]) if row else None
        if row is None or device_code is None:
            return None
        return {"device_code": device_code, "code": row[1], "page": row[3]}

    def wait_for(self, subject: str, device_code: str, code: str, seconds: int,
                 page: str) -> None:
        with self.lock, self._db() as db:
            db.execute("INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?, ?)",
                       (subject, self.cipher.encrypt(device_code.encode()).decode(), code,
                        self.clock() + seconds, page))

    def drop_pending(self, subject: str) -> None:
        with self.lock, self._db() as db:
            db.execute("DELETE FROM pending WHERE subject = ?", (subject,))
