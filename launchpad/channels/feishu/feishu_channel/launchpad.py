"""Launchpad's ``/v1`` API, on the host's loopback only.

The channel key is honoured by the back end only on a request from the host itself that
did not pass the public entrance, so this client refuses to be pointed anywhere else: a
plain-HTTP address of a loopback host, no redirect followed, no proxy from the
environment. Nothing it sends or receives is logged.
"""

from __future__ import annotations

import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

CHANNEL_HEADER = "X-Launchpad-Channel"
SUBJECT_HEADER = "X-Launchpad-Channel-Subject"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def loopback_origin(url: str) -> str:
    """``url`` when it is ``http://<loopback address>:<port>``; ValueError otherwise."""
    parts = urllib.parse.urlsplit(url)
    try:
        local = ipaddress.ip_address(parts.hostname or "").is_loopback
    except ValueError:
        local = False
    if parts.scheme != "http" or not local or parts.port is None or parts.path not in ("", "/") \
            or parts.query or parts.fragment or parts.username:
        raise ValueError("LAUNCHPAD_URL must be http://<loopback address>:<port> — the channel "
                         "key counts only from the host itself")
    host = parts.hostname or ""
    return f"http://{f'[{host}]' if ':' in host else host}:{parts.port}"


class Launchpad:
    def __init__(self, origin: str, channel_key: str) -> None:
        self.origin, self.key = loopback_origin(origin), channel_key
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    def call(self, method: str, path: str, body: Any = None, *, credential: str | None = None,
             subject: str | None = None, timeout: float = 30) -> tuple[int, dict[str, Any]]:
        """``(status, document)``; status 0 when Launchpad could not be reached."""
        headers = {"Accept": "application/json", CHANNEL_HEADER: self.key}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        if subject:
            headers[SUBJECT_HEADER] = subject
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.origin + path, data=data, headers=headers,  # noqa: S310
                                         method=method)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        except (urllib.error.URLError, OSError):
            return 0, {}
        try:
            document = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            document = {}
        return status, document if isinstance(document, dict) else {}
