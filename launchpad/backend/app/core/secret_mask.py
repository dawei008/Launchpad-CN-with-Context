"""Known secret values never reach text a member can read.

A job's record (`Job.log`, `Job.error`, a stage's `detail`, `Agent.error`) is readable by
every member, and what goes into it is often text this backend did not write: a build
tool's output, an AWS error, an exception from a library. `mask()` replaces every value
this process knows to be a secret with `[redacted]` before such text is stored or answered:
the columns that hold such text call it themselves (`core/masked_columns.py`), the
writers of stage details kept in plain JSON call it where they write, and so does whoever
quotes a tool's output in an error.
It is the last line, not the control — what keeps a build tool from seeing the secrets in
the first place is `core/build_env.py`.

The values it knows:

* every `SecretStr` field of `Settings` (the built-in administrator's password, the
  session-secret override, the identity provider's client secret),
* every process environment variable whose NAME says it is a credential — except the
  backend's own `LAUNCHPAD_*` variables, for which `Settings` is the authority (the host's
  `LAUNCHPAD_CONSOLE_TLS_SECRET` is the NAME of a Secrets Manager secret, and masking it
  would blank that name out of every AWS error that mentions it),
* the password in the user-info part of the package index and proxy addresses,
* the session signing key in `Settings.session_secret_file` — read here, never created.

The match is exact, on the value and on its JSON-escaped form (a job log is JSONL): a
secret that a tool printed percent-encoded or otherwise transformed is not recognised, and
neither is half of one — which is why text is cut with `clip()`, after masking, never
before.
A value shorter than `MIN_LENGTH` is not masked: replacing every occurrence of a short
string would shred the text, and no secret of this product is that short (the production
password rule alone asks for twenty characters).
"""

import json
import os
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import SecretStr

from app.core.config import get_settings

MASK = "[redacted]"
MIN_LENGTH = 8

# The LAST word of the name (`_`-separated): `AWS_SESSION_TOKEN` and `OPENAI_API_KEY` are
# credentials; `LAUNCHPAD_EVAL_RUN_TOKEN_BUDGET` is a number and
# `LAUNCHPAD_SESSION_SECRET_FILE` a path.
_SECRET_NAME_RE = re.compile(
    r"(?:^|_)(?:PASSWORD|PASSWD|SECRET|TOKEN|CREDENTIALS?|API_?KEY|ACCESS_KEY|PRIVATE_KEY)$",
    re.IGNORECASE,
)
# The backend's own settings: a secret among them is a `SecretStr` field, by convention
# and by `core/config.py` — the name rule is for everybody else's variables.
_OWN_PREFIX = "LAUNCHPAD_"
_ADDRESS_NAMES = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
    "UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_INDEX", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL",
)

# (path, mtime, size) -> content, so the signing key's file is read once per change
_file_cache: dict[tuple[str, int, int], str] = {}
_lock = threading.Lock()


def _file_secret(path_text: str) -> str:
    """The content of a secret's file, or `""` when there is none (yet)."""
    try:
        stat = os.stat(path_text)
        key = (path_text, stat.st_mtime_ns, stat.st_size)
        with _lock:
            if key not in _file_cache:
                _file_cache.clear()
                _file_cache[key] = Path(path_text).read_text(encoding="utf-8").strip()
            return _file_cache[key]
    except (OSError, UnicodeDecodeError):
        return ""


def _address_password(address: str) -> str:
    try:
        return urlsplit(address).password or ""
    except ValueError:
        return ""


def known_values() -> list[str]:
    """Every secret value to mask, longest first (a secret that contains another is
    replaced whole)."""
    settings = get_settings()
    values: set[str] = set()
    for name in type(settings).model_fields:
        field = getattr(settings, name, None)
        if isinstance(field, SecretStr):
            values.add(field.get_secret_value())
    for name, value in os.environ.items():
        if _SECRET_NAME_RE.search(name) and not name.startswith(_OWN_PREFIX):
            values.add(value)
    addresses = [settings.pip_index_url, settings.pip_extra_index_url or ""]
    addresses += [os.environ.get(name, "") for name in _ADDRESS_NAMES]
    values.update(_address_password(address) for address in addresses)
    values.add(_file_secret(settings.session_secret_file))
    return sorted((v for v in values if len(v) >= MIN_LENGTH), key=len, reverse=True)


def _spellings(value: str) -> list[str]:
    """`value` as it stands and as JSON writes it inside a string — a job's log is JSONL,
    so a secret holding a quote, a backslash or a line break (a PEM key, a proxy password)
    sits there escaped."""
    escaped = {json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]}
    return [value, *sorted(escaped - {value})]


def mask(text: str) -> str:
    """`text` with every known secret value replaced by `[redacted]`."""
    if not text:
        return text
    for value in known_values():
        for spelling in _spellings(value):
            if spelling in text:
                text = text.replace(spelling, MASK)
    return text


def masked(value: Any) -> Any:
    """`value` — JSON-like — with every string in it masked; containers are copied, never
    rewritten, and keys are left alone (they are identifiers)."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {key: masked(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [masked(item) for item in value]
    return value


def clip(text: str, limit: int) -> str:
    """`text` masked, THEN cut to `limit` characters — how exception or tool text is
    shortened (`shorten` and `clip_tail` are the same order for other ends). Cut first and
    the cut can fall inside a secret, leaving its beginning where the exact match no
    longer sees it; `tests/test_secret_mask.py` scans `app/` for a slice on such text that
    does not go through here."""
    return mask(text)[:limit]


def shorten(text: str, limit: int) -> str:
    """`clip` that says something was cut: masked, THEN at most `limit` characters, the
    last of them `…` when the text was longer."""
    text = mask(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def clip_tail(text: str, limit: int) -> str:
    """`clip` for output whose END matters (a tool's last lines): masked, then the tail."""
    return mask(text)[-limit:]
