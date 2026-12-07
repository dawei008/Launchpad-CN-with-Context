"""Path table of the entry (interfaces/entry-contract.md), as a pure function of the raw request target.

The decision is taken on the bytes the client sent, before any decoding by a framework, and the path is forwarded
upstream unchanged. A path that could mean something else after decoding or normalisation is refused here, so the
entry and the server behind it can never disagree about which prefix a request belongs to.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from urllib.parse import unquote

from .bundled_idp import IDP_PREFIXES

API_PREFIX = "/api/"
# The prefixes of the identity provider that is deployed with the product, when the deployment has one
# (bundled_idp.py). They are classified here like every other prefix; whether they lead anywhere is the
# application's to say: without ENTRY_IDP_ORIGIN they answer 404.
AGENTCORE_SERVE_PREFIX = "/agentcore/serve/"
AGENTCORE_MCP_PREFIX = "/agentcore/mcp/"
HEALTH_PATH = "/healthz"
FILES_PREFIX = "/files/"
# The root says that the entry has no pages (notice.py, served by static.py).
NOTICE_PATHS = frozenset({"/", "/index.html"})
# Public files of the site bucket: what is offered for download (the MCP proxy's source, the CA certificate),
# the optional sample questions of a namespace, and the description of the deployment that tools read.
# Nothing else of the bucket is served, whatever is in it.
PUBLIC_FILE_PREFIXES = ("/downloads/", "/questions/")
RUNTIME_CONFIG_PATH = "/runtime-config.json"

# First path segments with routes of their own; under them only literal prefixes lead anywhere. "files" is the
# prefix of download tickets (docs/cn/interfaces/api-auth.md section 7.3); it answers 404 unless the entry runs
# in entry-iam mode.
_RESERVED_FIRST_SEGMENTS = frozenset({"api", "idp", "agentcore", "files"})
# How many times a path under /api/ is decoded when looking for a hidden dot segment or backslash.
_API_DECODE_ROUNDS = 3
# After a prefix, AgentCore accepts the bare prefix or the operation name the data plane itself uses.
_AGENTCORE_TAILS = frozenset({"", "invocations"})

_AGENTCORE_ROUTES = (
    (AGENTCORE_SERVE_PREFIX, "AGENTCORE_SERVE"),
    (AGENTCORE_MCP_PREFIX, "AGENTCORE_MCP"),
)

_CONTROL_RE = re.compile(r"[\x00-\x20\x7f]")
_ENCODED_CONTROL_RE = re.compile(r"%(?:[01][0-9a-f]|7f|5c)", re.IGNORECASE)  # controls and backslash
_ENCODED_SLASH_OR_PERCENT_RE = re.compile(r"%(?:2f|25)", re.IGNORECASE)
# A control character that only appears after a second or later decoding (%2500, %250d%250a). A space is not
# one of them: an identifier that contains "%20" arrives as %2520.
_DECODED_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_BAD_ESCAPE_RE = re.compile(r"%(?![0-9a-fA-F]{2})")


class Target(Enum):
    """Where a request goes."""

    HEALTH = "health"
    API = "api"
    IDP = "idp"
    AGENTCORE_SERVE = "agentcore-serve"
    AGENTCORE_MCP = "agentcore-mcp"
    NOTICE = "notice"
    PUBLIC_FILE = "public-file"
    FILES = "files"
    NOT_FOUND = "not-found"
    BAD_REQUEST = "bad-request"


@dataclass(frozen=True, slots=True)
class Route:
    """Routing decision. ``upstream_target`` is the raw path and query to send upstream, when there is one."""

    target: Target
    path: str = ""
    upstream_target: str = ""
    reason: str = ""


def _has_dot_segment(decoded_path: str) -> bool:
    # ";" starts a path parameter on some servers ("..;x" is then read as ".."), so compare without it.
    return any(segment.split(";", 1)[0] in {".", ".."} for segment in re.split(r"[/\\]", decoded_path))


def _hides_traversal(decoded_once: str) -> bool:
    """Whether further decoding of an /api/ path yields a dot segment, a backslash or a control character.

    Examples: ``%252e%252e``, ``%255c``, ``%2500``.

    ``decoded_once`` has already passed the dot-segment check. A path that is still changing after
    ``_API_DECODE_ROUNDS`` more rounds is refused as well: no identifier needs that much encoding.
    """
    current = decoded_once
    for _ in range(_API_DECODE_ROUNDS):
        try:
            following = unquote(current, errors="strict")
        except UnicodeDecodeError:
            return True
        if following == current:
            return False
        if "\\" in following or _has_dot_segment(following) or _DECODED_CONTROL_RE.search(following):
            return True
        current = following
    return unquote(current, errors="replace") != current


def first_segment(path: str) -> str:
    """The first path segment as the routing table compares it.

    Decoded, lower-cased, trailing dots and spaces dropped: ``/FILES/x``, ``/%66iles/x`` and ``/files./x`` all
    give ``files``.
    """
    return unquote(path, errors="replace").lstrip("/").split("/", 1)[0].lower().rstrip(". ")


def classify(raw_target: str) -> Route:
    """Classify a raw request target (``path[?query]`` exactly as received)."""
    path, separator, query = raw_target.partition("?")
    if not path.startswith("/") or "#" in raw_target:
        return Route(Target.BAD_REQUEST, path, reason="not an origin-form target")
    if _CONTROL_RE.search(raw_target) or "\\" in path:
        return Route(Target.BAD_REQUEST, path, reason="control character or backslash")
    if _BAD_ESCAPE_RE.search(path) or _ENCODED_CONTROL_RE.search(path):
        return Route(Target.BAD_REQUEST, path, reason="malformed or forbidden percent-escape")
    try:
        decoded = unquote(path, errors="strict")
    except UnicodeDecodeError:
        return Route(Target.BAD_REQUEST, path, reason="percent-escapes are not UTF-8")
    if _has_dot_segment(decoded):
        return Route(Target.BAD_REQUEST, path, reason="dot segment")

    if path == HEALTH_PATH:
        return Route(Target.HEALTH, path)

    # Trailing dots and spaces are dropped for this test only: "/idp./x" is not a file of the bucket either.
    if first_segment(path) not in _RESERVED_FIRST_SEGMENTS:
        # The entry has no web application: its root says so, a handful of public files are served, and every
        # other path does not exist.
        if path in NOTICE_PATHS:
            return Route(Target.NOTICE, path)
        if path == RUNTIME_CONFIG_PATH or path.startswith(PUBLIC_FILE_PREFIXES):
            return Route(Target.PUBLIC_FILE, path)
        return Route(Target.NOT_FOUND, path, reason="no page is served here")

    # Reserved namespaces: only literal, case-sensitive prefixes are served; everything else is 404.
    upstream = path + separator + query
    if path.startswith(API_PREFIX):
        # The data pages send identifiers such as ontology IRIs as ONE percent-encoded segment
        # (/ontologies/http%3A%2F%2Fexample.org%2Fonto/download), so an encoded slash, percent sign or
        # semicolon is data here and the path goes upstream byte for byte: not refused, not decoded, not
        # re-encoded (interfaces/entry-contract.md). What stays refused is what could change which resource
        # the path names: an empty or dot segment, a raw ";" and anything that turns into a dot segment or a
        # backslash after further decoding. Whatever the path contains, it is only ever appended to the API's
        # own invoke URL; it cannot select another backend.
        if "//" in path or ";" in path or _hides_traversal(decoded):
            return Route(Target.BAD_REQUEST, path, reason="ambiguous path under /api/")
        return Route(Target.API, path, upstream_target=upstream[len(API_PREFIX) - 1 :])
    if path.startswith(IDP_PREFIXES):
        # ";" (a path parameter, also as %3B): docs/cn/interfaces/idp.md section 4 lists it among the spellings
        # that must be refused, not forwarded; the same holds under /api/.
        if "//" in path or ";" in decoded or _ENCODED_SLASH_OR_PERCENT_RE.search(path):
            return Route(Target.BAD_REQUEST, path, reason="ambiguous path under /idp/")
        return Route(Target.IDP, path, upstream_target=upstream)
    for prefix, target in _AGENTCORE_ROUTES:
        if path.startswith(prefix) and path[len(prefix) :] in _AGENTCORE_TAILS:
            return Route(Target[target], path)
    if path.startswith(FILES_PREFIX):
        # Download tickets (interfaces/entry-contract.md). The ticket and anything after it go to the handler
        # as received; it answers 404 for whatever is not exactly one ticket.
        return Route(Target.FILES, path, upstream_target=upstream[len(FILES_PREFIX) :])
    return Route(Target.NOT_FOUND, path, reason="reserved prefix without a route")
