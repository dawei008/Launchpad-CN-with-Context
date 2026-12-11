# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Service mode: the MCP server on the channel of one configured service principal.

A service runtime is a second MCP runtime that exactly one IAM role may invoke (a
resource policy with an explicit Deny on the runtime and its endpoint). AgentCore tells
the container nothing about the caller, and the runtime's header allow-list is empty, so
in this mode **who may call** is configuration, never the request:

* the channel belongs to ``MCP_SERVICE_PRINCIPAL`` (the ``sub`` of a confidential
  Keycloak client's service account), with no groups and no e-mail. A call that carries
  a user's access token in ``params._meta`` is carried out as that user, once this
  runtime has verified the token itself (``coa_mcp.end_user``); a call without one is
  refused;
* the principal's control item in the shared table must say "enabled" for the runtime
  that is deployed now — absent, the endpoint refuses every tool call;
* the namespace is pinned, by that same control item (``namespaces``), which is read at
  every tool call: an operator sets it after the deployment and may change it without
  one. No pin in the item, or one that is not a set of namespace ids, and the endpoint
  refuses every tool call — there is no default namespace and no "all of them". The
  pin is checked before any argument is looked at and before any grant is looked up; it
  narrows what the grant allows, it does not replace the grant;
* tool arguments are held to an allow-list, and shared counters limit calls per minute
  and per day across every instance of the runtime;
* the token the serve runtime requires is the verified user's own.

The mode is on only when ``MCP_SERVICE_PRINCIPAL`` is set. Without it nothing in this
module is used and the server offers the stock tools. ``initialize`` and ``tools/list``
touch neither the identity provider nor the table: only a tool call does.

Contract: ``docs/cn/interfaces/mcp-service-identity.md``.
"""

from __future__ import annotations

import functools
import hashlib
import os
import random
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import boto3
import structlog
from botocore.exceptions import BotoCoreError, ClientError
from coa_common.aws_config import sync_boto_config

logger = structlog.get_logger(__name__)

PRINCIPAL_ENV = "MCP_SERVICE_PRINCIPAL"
TABLE_ENV = "MCP_SERVICE_RATE_TABLE"
# The namespaces table, read for the names of the data domains it lists (``NamespaceNames``).
# Optional: without it the list carries the names recorded at a console opening only.
DATA_DOMAIN_NAMES_TABLE_ENV = "MCP_SERVICE_DATA_DOMAIN_NAMES_TABLE"
RUNTIME_ARN_PARAMETER_ENV = "MCP_SERVICE_RUNTIME_ARN_PARAMETER"
RUNTIME_NAME_ENV = "MCP_SERVICE_RUNTIME_NAME"
CA_PARAMETER_ENV = "MCP_SERVICE_CA_PARAMETER"
ALLOWED_MODES_ENV = "MCP_SERVICE_ALLOWED_MODES"
ALLOWED_STRATEGIES_ENV = "MCP_SERVICE_ALLOWED_STRATEGIES"
ALLOWED_TIER_OVERRIDES_ENV = "MCP_SERVICE_ALLOWED_TIER_OVERRIDES"
MAX_RESULTS_ENV = "MCP_SERVICE_MAX_RESULTS"
DEFAULT_MAX_RESULTS_ENV = "MCP_SERVICE_DEFAULT_MAX_RESULTS"
DEFAULT_INCLUDE_PROPERTIES_ENV = "MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES"
MAX_TIMEOUT_MS_ENV = "MCP_SERVICE_MAX_TIMEOUT_MS"
CALLS_PER_MINUTE_ENV = "MCP_SERVICE_CALLS_PER_MINUTE"
CALLS_PER_DAY_ENV = "MCP_SERVICE_CALLS_PER_DAY"
MAX_CONCURRENT_ENV = "MCP_SERVICE_MAX_CONCURRENT_CALLS"
CM_SESSIONS_ENV = "MCP_SERVICE_CM_SESSIONS"
USER_ISSUER_ENV = "MCP_SERVICE_USER_ISSUER"
USER_JWKS_URI_ENV = "MCP_SERVICE_USER_JWKS_URI"
USER_USERINFO_URL_ENV = "MCP_SERVICE_USER_USERINFO_URL"
USER_AUDIENCE_ENV = "MCP_SERVICE_USER_AUDIENCE"
USER_AUTHORIZED_PARTIES_ENV = "MCP_SERVICE_USER_AUTHORIZED_PARTIES"
# The KMS key(s) a user's token sealed for this runtime is decrypted with (coa_mcp.sealed_token):
# key ARNs, one - or two while a key is being replaced. Unset: no sealed token can be opened.
USER_TOKEN_KEYS_ENV = "MCP_SERVICE_USER_TOKEN_KEYS"
# The control item's attribute that says which form of a user's token is taken, and the one
# value besides "no such attribute" under which a clear token is still verified.
USER_TOKEN_FORM_ATTRIBUTE = "userTokenForm"
USER_TOKEN_FORM_EITHER = "either"
USER_TOKEN_FORM_SEALED = "sealed"

DEFAULT_ALLOWED_MODES = ("standard",)
DEFAULT_ALLOWED_STRATEGIES = ("nl_to_sql",)
DEFAULT_MAX_RESULTS = 200
# What describe_schema and graph_traversal return when the caller names no maxResults.
# The cap above is a limit, not a sensible answer size: with it as the default, one call
# without the argument can put 41,000 (describe_schema) or 101,000 (graph_traversal)
# characters into a model's context.
DEFAULT_RESULT_SIZE = 25
# What describe_schema's includeProperties is when the caller does not say. True is what
# the stock tool does. The default result size does not make that answer small: a
# namespace of 19 classes still returns 41,339 characters with it, because each class
# carries its properties. Whether this endpoint should leave them
# out by default is for whoever deploys it to decide; an identity
# can be configured either way (MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES).
DEFAULT_INCLUDE_PROPERTIES = True
# The budget of one tool call, and the most a caller may ask for (``timeoutMs``). It has to hold
# the one thing that is slow through no fault of the question: serve's microVM being replaced
# while the call is under way. The call is cut up to 5 s after it was
# sent, and the new microVM answers 7 to 19 s after the old one ended - so up to about 28 s
# with the answer, which 30 s would hold only just. 45 s leaves 17 s.
# Why not more: this plus the 2 s of grace (service_tools) plus what the gateway adds outside
# the container (about 3 s) must stay under the point where the calling chain cuts a
# call, and the shortest link is the console's own "try a tool" call, which waits 60 s. An
# agent's gateway client waits 300 s for a read, and AWS gives a gateway invocation 15 minutes.
DEFAULT_MAX_TIMEOUT_MS = 45_000
DEFAULT_CALLS_PER_MINUTE = 120
DEFAULT_CALLS_PER_DAY = 10_000
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_CM_SESSIONS = 1
MAX_CM_SESSIONS = 4

_COUNTER_TTL_MINUTE_S = 3600
_COUNTER_TTL_DAY_S = 3 * 24 * 3600
_CONTROL_SORT_KEY = "CONTROL"
_STORE_ATTEMPTS = 3
_STORE_BACKOFF_S = 0.05
_TRANSIENT_STORE_ERRORS = frozenset(
    {
        "ProvisionedThroughputExceededException",
        "ThrottlingException",
        "RequestLimitExceeded",
        "InternalServerError",
        "TransactionConflictException",
    }
)
# The gate's own clients (the table and the parameter): 2 s to connect, 3 s to read, one retry -
# about 10 s at most for one call, where botocore's defaults allow a minute per attempt. Both
# answer in milliseconds from inside the region; a store that does not is an outage, and the gate
# refuses on an outage. It also bounds how long a call that has read the control item can still
# be on its way to the tool (see CallGate).
_GATE_CLIENT_CONFIG = sync_boto_config(read_timeout=3)
# How long the deployed runtime's ARN is remembered: a replaced runtime stops serving within this.
_DEPLOYED_RUNTIME_CACHE_S = 30.0
NOT_ENABLED_MESSAGE = "This service identity is not enabled"
# What a calling agent's model reads when a call is refused for the namespace it names, or
# for naming none. Each sentence keeps its first clause (operator tools match on it) and
# then says what to do about it.
NO_NAMESPACE_MESSAGE = (
    "This service endpoint serves no namespace: no data domain is open to agents yet. "
    "The owner of a data domain, or a platform administrator, opens one on its page in the console"
)
LIST_TOOL_NAME = "list_data_domains"
NAMESPACE_REQUIRED_MESSAGE = (
    "namespaceId is required: more than one data domain is open to agents. "
    f"Call {LIST_TOOL_NAME} to see the ones this user may use, then repeat the call with the namespaceId of one of them"
)
# Two sentences for a value that is not the ID of an open data domain. Neither says more
# to a caller than "a data domain of this name is open to agents": whether this user has
# been granted it is answered by the list, for the user of the call only.
#
# The value is no ID of an open data domain. That is not the same as "the user has no
# grant", and the wording must not let a model tell its user so: a data domain that is
# missing from the list is closed to agents OR not granted to this user, and the two are
# mended by different people in different places.
NAMESPACE_NOT_OPEN_MESSAGE = (
    "This service endpoint does not serve the requested namespace: no data domain with that namespaceId "
    "is open to agents. A namespaceId is an ID, not a data domain's name. "
    f"Call {LIST_TOOL_NAME} to see the ones this user may use. A data domain that is not listed there is either "
    "not open to agents (its owner or a platform administrator opens it on its page in the console) "
    "or not granted to this user (its owner grants access on its Permissions page)"
)
# The value is the recorded name of a data domain that IS open: the caller's model took the
# name for the ID, usually because the list it was given was empty.
NAMESPACE_NAMED_MESSAGE = (
    "This service endpoint does not serve the requested namespace: that value is the name of a data domain "
    "that is open to agents, not its namespaceId. "
    f"Call {LIST_TOOL_NAME} for the namespaceId. If the data domain is not listed there, it is open to agents "
    "and this user has not been granted it: its owner grants access on its Permissions page in the console"
)
# The pin in the control item: a string set of this many namespace ids at most, each of this
# shape.
MAX_PINNED_NAMESPACES = 10
_NAMESPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# What the control plane makes a namespace ID as. A data domain's name is lowercase letters,
# digits and hyphens: one of this shape is taken for an ID, never looked up as a name.
_NAMESPACE_UUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_RUNTIME_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")


class ServiceRefusal(Exception):  # noqa: N818 - a refusal is an outcome, not an error of the program
    """A tool call the service runtime will not carry out.

    ``reason`` is a fixed code for the audit log and the alarm; ``str()`` is the text the
    MCP client sees. Neither carries a secret, a token or another namespace's name.
    """

    def __init__(self, reason: str, message: str) -> None:
        """Keep the audit code beside the client-visible text."""
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ServiceConfig:
    """Everything the service runtime is told at deployment; nothing here comes from a request."""

    principal: str
    table_name: str
    runtime_arn_parameter: str
    runtime_name: str
    ca_parameter: str
    # What a user's access token in ``params._meta`` must be to be acted on (coa_mcp.end_user):
    # the issuer, the one audience accepted, the applications it may come from, and the address at which
    # the identity provider says whether the token is still good (its ``userinfo`` endpoint; given, not
    # derived from the issuer: every provider puts it somewhere else).
    user_issuer: str
    user_userinfo_url: str
    user_audience: str
    user_authorized_parties: tuple[str, ...]
    user_jwks_uri: str | None = None
    allowed_modes: tuple[str, ...] = DEFAULT_ALLOWED_MODES
    allowed_strategies: tuple[str, ...] = DEFAULT_ALLOWED_STRATEGIES
    allowed_tier_overrides: tuple[int, ...] = ()
    max_results: int = DEFAULT_MAX_RESULTS
    default_max_results: int = DEFAULT_RESULT_SIZE
    default_include_properties: bool = DEFAULT_INCLUDE_PROPERTIES
    max_timeout_ms: int = DEFAULT_MAX_TIMEOUT_MS
    calls_per_minute: int = DEFAULT_CALLS_PER_MINUTE
    calls_per_day: int = DEFAULT_CALLS_PER_DAY
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    cm_sessions: int = DEFAULT_CM_SESSIONS
    data_domain_names_table: str | None = None
    # The KMS keys (ARNs) a sealed user token may be decrypted with; empty: none can be opened.
    user_token_keys: tuple[str, ...] = ()

    @property
    def userinfo_url(self) -> str:
        """Where the identity provider says whether a user's token is still good."""
        return self.user_userinfo_url


@dataclass(frozen=True)
class ServiceControl:
    """What the principal's control item says, as one tool call read it at its start.

    A call is carried out under the item it read: a change to the item — the pin, the
    limits, the switch — holds for every call that reads it afterwards, which is the
    next one (the read is consistent and nothing of it is remembered).
    """

    namespaces: tuple[str, ...]
    calls_per_minute: int
    calls_per_day: int
    # What each open namespace was called when it was opened in the console
    # (``namespaceOpenings`` in the item): ``name``, ``displayName``, ``description``. A
    # record for the list of data domains only, used there when the namespace's own record
    # cannot be read (``NamespaceNames``); no call is decided by it.
    labels: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # ``userTokenForm`` of the item as :func:`sealed_only` reads it: a clear user token is refused.
    sealed_only: bool = False


_LABEL_KEYS = {"name": 64, "displayName": 256, "description": 300}


# What the agent-access function writes as ``namespacesSetBy`` (coa_control_plane.agent_access.handler).
_CONSOLE_WRITER = "console:"


def sealed_only(control: Mapping[str, Any]) -> bool:
    """Whether the control item takes a user's token only sealed for this runtime.

    A clear token is still verified in exactly two cases: the item has no ``userTokenForm``
    (an environment that has not been switched yet) or the attribute is the string
    ``either``. Everything else - ``sealed``, another spelling of it, another type, an empty
    string - is sealed only: a slip of the hand in the item refuses calls, where it would
    otherwise quietly keep clear tokens accepted.
    """
    if USER_TOKEN_FORM_ATTRIBUTE not in control:
        return False
    return control[USER_TOKEN_FORM_ATTRIBUTE] != {"S": USER_TOKEN_FORM_EITHER}


def _labels(control: Mapping[str, Any], namespaces: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """The names recorded with the open namespaces, read leniently: anything unreadable is no label.

    The records are the console's (the agent-access function writes them with the open
    set and marks the set ``console:<sub>``). After the set was changed by another way
    none of them is known to describe a namespace as it was opened, so none is used: the
    list of data domains then carries the ids alone.
    """
    by = control.get("namespacesSetBy")
    writer = by.get("S") if isinstance(by, dict) else None
    if not isinstance(writer, str) or not writer.startswith(_CONSOLE_WRITER):
        return {}
    raw = control.get("namespaceOpenings")
    entries = raw.get("M") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    labels: dict[str, dict[str, str]] = {}
    for namespace in namespaces:
        entry = entries.get(namespace)
        fields = entry.get("M") if isinstance(entry, dict) else None
        if not isinstance(fields, dict):
            continue
        label: dict[str, str] = {}
        for key, limit in _LABEL_KEYS.items():
            value = fields.get(key)
            text = value.get("S") if isinstance(value, dict) else None
            if isinstance(text, str) and text.strip():
                label[key] = text[:limit]
        if label:
            labels[namespace] = label
    return labels


def _words(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _true_or_false(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value not in ("true", "false"):
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def _required(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise ValueError(f"{name} must be set in service mode")
    return value


def _user_token_keys(env: Mapping[str, str]) -> tuple[str, ...]:
    from .sealed_token import key_arns  # noqa: PLC0415 - sealed_token imports nothing of this module

    try:
        return key_arns(env.get(USER_TOKEN_KEYS_ENV) or "")
    except ValueError as exc:
        raise ValueError(f"{USER_TOKEN_KEYS_ENV}: {exc}") from None


def load_service_config(env: Mapping[str, str] | None = None) -> ServiceConfig | None:
    """The service configuration, or ``None`` when the server is not in service mode.

    Service mode is selected by ``MCP_SERVICE_PRINCIPAL`` alone. Once it is set every
    other mandatory setting must be present and well formed, or this raises and the
    server does not start: a service runtime with a missing setting or limit must not
    come up half configured. Only names are checked here — the identity
    provider and the table are first touched by a tool call. The namespace pin is not
    among them: it is in the control item (:class:`CallGate`).
    """
    env = os.environ if env is None else env
    raw_principal = env.get(PRINCIPAL_ENV)
    if raw_principal is None:
        return None
    principal = raw_principal.strip()
    if not principal:
        raise ValueError(f"{PRINCIPAL_ENV} is set but empty")
    runtime_name = _required(env, RUNTIME_NAME_ENV)
    if not _RUNTIME_NAME.fullmatch(runtime_name):
        raise ValueError(f"{RUNTIME_NAME_ENV} is not an AgentCore runtime name")
    user_issuer = _required(env, USER_ISSUER_ENV).rstrip("/")
    if urllib.parse.urlsplit(user_issuer).scheme != "https":
        raise ValueError(f"{USER_ISSUER_ENV} must be an https URL: a user's token travels on that connection")
    user_userinfo_url = _required(env, USER_USERINFO_URL_ENV)
    if urllib.parse.urlsplit(user_userinfo_url).scheme != "https":
        raise ValueError(f"{USER_USERINFO_URL_ENV} must be an https URL: a user's token travels on that connection")
    user_authorized_parties = _words(env.get(USER_AUTHORIZED_PARTIES_ENV) or "")
    if not user_authorized_parties:
        raise ValueError(f"{USER_AUTHORIZED_PARTIES_ENV} must name at least one application in service mode")
    tiers_raw = _words(env.get(ALLOWED_TIER_OVERRIDES_ENV) or "")
    try:
        tiers = tuple(int(t) for t in tiers_raw)
    except ValueError as exc:
        raise ValueError(f"{ALLOWED_TIER_OVERRIDES_ENV} must be a comma-separated list of 1, 2, 3") from exc
    if any(t not in (1, 2, 3) for t in tiers):
        raise ValueError(f"{ALLOWED_TIER_OVERRIDES_ENV} must be a comma-separated list of 1, 2, 3")
    cm_sessions = _positive_int(env, CM_SESSIONS_ENV, DEFAULT_CM_SESSIONS)
    if cm_sessions > MAX_CM_SESSIONS:
        raise ValueError(f"{CM_SESSIONS_ENV} may not exceed {MAX_CM_SESSIONS}")
    max_results = _positive_int(env, MAX_RESULTS_ENV, DEFAULT_MAX_RESULTS)
    if env.get(DEFAULT_MAX_RESULTS_ENV) is None:
        default_max_results = min(DEFAULT_RESULT_SIZE, max_results)
    else:
        default_max_results = _positive_int(env, DEFAULT_MAX_RESULTS_ENV, DEFAULT_RESULT_SIZE)
        if default_max_results > max_results:
            raise ValueError(f"{DEFAULT_MAX_RESULTS_ENV} may not exceed {MAX_RESULTS_ENV} ({max_results})")
    modes = _words(env[ALLOWED_MODES_ENV]) if ALLOWED_MODES_ENV in env else DEFAULT_ALLOWED_MODES
    strategies = _words(env[ALLOWED_STRATEGIES_ENV]) if ALLOWED_STRATEGIES_ENV in env else DEFAULT_ALLOWED_STRATEGIES
    return ServiceConfig(
        principal=principal,
        table_name=_required(env, TABLE_ENV),
        runtime_arn_parameter=_required(env, RUNTIME_ARN_PARAMETER_ENV),
        runtime_name=runtime_name,
        ca_parameter=_required(env, CA_PARAMETER_ENV),
        user_issuer=user_issuer,
        user_userinfo_url=user_userinfo_url,
        user_audience=_required(env, USER_AUDIENCE_ENV),
        user_authorized_parties=user_authorized_parties,
        user_jwks_uri=(env.get(USER_JWKS_URI_ENV) or "").strip() or None,
        allowed_modes=modes,
        allowed_strategies=strategies,
        allowed_tier_overrides=tiers,
        max_results=max_results,
        default_max_results=default_max_results,
        default_include_properties=_true_or_false(env, DEFAULT_INCLUDE_PROPERTIES_ENV, DEFAULT_INCLUDE_PROPERTIES),
        max_timeout_ms=_positive_int(env, MAX_TIMEOUT_MS_ENV, DEFAULT_MAX_TIMEOUT_MS),
        calls_per_minute=_positive_int(env, CALLS_PER_MINUTE_ENV, DEFAULT_CALLS_PER_MINUTE),
        calls_per_day=_positive_int(env, CALLS_PER_DAY_ENV, DEFAULT_CALLS_PER_DAY),
        max_concurrent=_positive_int(env, MAX_CONCURRENT_ENV, DEFAULT_MAX_CONCURRENT),
        cm_sessions=cm_sessions,
        data_domain_names_table=(env.get(DATA_DOMAIN_NAMES_TABLE_ENV) or "").strip() or None,
        user_token_keys=_user_token_keys(env),
    )


# ── The pin and the option allow-list ───────────────────────────────────────


def pinned_namespace(control: ServiceControl, requested: str | None) -> str:
    """The namespace this call is for, or a refusal. The first check of what a call asks for.

    ``control`` is the control item as this call read it (:meth:`CallGate.control`). With
    one namespace pinned an absent value means that namespace. A value that is not
    pinned is refused before any grant is looked up; the message does not list the pin.
    It says one more thing when the value is the recorded name of an open data domain:
    that it is a name, and that such a data domain is open.

    An endpoint that can list the data domains of a call's user starts with
    :func:`namespace_to_choose` instead.
    """
    if requested is None or requested == "":
        if len(control.namespaces) != 1:
            raise ServiceRefusal("namespace_required", NAMESPACE_REQUIRED_MESSAGE)
        return control.namespaces[0]
    if requested not in control.namespaces:
        raise not_pinned(control, requested)
    return requested


def not_pinned(control: ServiceControl, requested: str) -> ServiceRefusal:
    """The refusal of a value that is no pinned namespace ID, said as :func:`pinned_namespace` says it."""
    # Same reason code either way: nothing that counts or alarms on it changes.
    named = is_open_domain_name(control, requested)
    return ServiceRefusal("namespace_not_pinned", NAMESPACE_NAMED_MESSAGE if named else NAMESPACE_NOT_OPEN_MESSAGE)


def is_open_domain_name(control: ServiceControl, value: str) -> bool:
    """Whether ``value`` is the name or display name recorded at the opening of a data domain that is open."""
    return any(
        value in (label.get("name"), label.get("displayName"))
        for namespace, label in control.labels.items()
        if namespace in control.namespaces
    )


def namespace_to_choose(control: ServiceControl, requested: str | None) -> str | None:
    """The namespace ID this call reads; ``None`` when it reads nothing and is answered with a choice; or a refusal.

    The first check of what a call asks for, on an endpoint that can list the data domains of
    a call's user. Only a pinned namespace ID is read, so that whatever judges a call by its
    arguments (a tool policy on the gateway) sees the ID of the data domain it reads. A value
    shaped like a namespace ID (the control plane makes them as UUIDs) that is not pinned is
    refused here, before any grant is looked up, with the sentence for a value that is no ID of
    an open data domain whatever it names: before the token nothing tells a name from an ID.
    Anything else - no value, whether one namespace is pinned or several, or a data domain's
    name - is ``None``: the tool answers with the data domains the verified user may view.
    """
    if requested in control.namespaces:
        return requested
    if requested and _NAMESPACE_UUID.fullmatch(requested):
        raise ServiceRefusal("namespace_not_pinned", NAMESPACE_NOT_OPEN_MESSAGE)
    return None


def bounded_limit(config: ServiceConfig, name: str, value: int | None) -> int:
    """A result-count argument held to the service cap; an absent value becomes the cap."""
    if value is None:
        return config.max_results
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ServiceRefusal("option_not_allowed", f"{name} must be a positive integer")
    if value > config.max_results:
        raise ServiceRefusal("option_not_allowed", f"{name} may not exceed {config.max_results} on this endpoint")
    return value


def default_limit(config: ServiceConfig, name: str, value: int | None) -> int:
    """A result-count argument of a tool with a default size: absent means that default, not the cap.

    An explicit value is held to the cap exactly as :func:`bounded_limit` holds it. The
    default never exceeds the cap, whatever the configuration says.
    """
    if value is None:
        return min(config.default_max_results, config.max_results)
    return bounded_limit(config, name, value)


def check_query_options(
    config: ServiceConfig,
    *,
    mode: str | None,
    strategy: str | None,
    tier_override: int | None,
    include_debug_info: bool | None,
    max_results: int | None,
    timeout_ms: int | None,
) -> dict[str, Any]:
    """The ``query`` tool's options as the service runtime will send them, or a refusal.

    Nothing is silently changed: a value outside the allow-list is refused and named.
    Absent ``maxResults`` and ``timeoutMs`` take the caps, so the stock defaults (1000
    rows, the transport timeout) never apply here.
    """
    if mode is not None and mode not in config.allowed_modes:
        raise ServiceRefusal("option_not_allowed", "mode is not available on this endpoint")
    if strategy is not None and strategy not in config.allowed_strategies:
        raise ServiceRefusal("option_not_allowed", "strategy is not available on this endpoint")
    if tier_override is not None and tier_override not in config.allowed_tier_overrides:
        raise ServiceRefusal("option_not_allowed", "tierOverride is not available on this endpoint")
    if include_debug_info:
        raise ServiceRefusal("option_not_allowed", "includeDebugInfo is not available on this endpoint")
    if timeout_ms is None:
        timeout = config.max_timeout_ms
    elif isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms < 1:
        raise ServiceRefusal("option_not_allowed", "timeoutMs must be a positive integer")
    elif timeout_ms > config.max_timeout_ms:
        raise ServiceRefusal("option_not_allowed", f"timeoutMs may not exceed {config.max_timeout_ms} on this endpoint")
    else:
        timeout = timeout_ms
    return {
        "mode": mode,
        "strategy": strategy,
        "tier_override": tier_override,
        "include_debug_info": False,
        "max_results": bounded_limit(config, "maxResults", max_results),
        "timeout_ms": timeout,
    }


def serve_session_scope(config: ServiceConfig, namespace_id: str, mcp_session_id: str | None) -> str:
    """The scope that, with the principal, names the serve microVM for a call.

    Never the MCP session itself: a gateway may open a session per call, and every new
    session would start a serve microVM. With the default pool of one this is the
    namespace, exactly ``SCL_CM_SESSION_SCOPE=caller``. A larger pool spreads MCP
    sessions over a fixed number of slots, so the number of microVMs stays bounded.
    """
    if config.cm_sessions <= 1:
        return namespace_id
    digest = hashlib.sha256((mcp_session_id or "").encode()).digest()
    slot = int.from_bytes(digest[:4], "big") % config.cm_sessions
    return namespace_id if slot == 0 else f"{namespace_id}#slot-{slot}"


# ── The shared gate: kill switch, namespace pin and call counters ───────────


class NamespaceNames:
    """What a namespace is called now: ``name``, ``displayName``, ``description`` of its own record.

    For the list of data domains only, whichever way the namespace was opened to agents
    (the console, or the initializer's action, which records no name) and whichever way
    the user holds the grant. Read after the grant resolver said the user may view it; no
    call is decided by it. ``None`` when there is no table to read, no record, or the read
    failed: the list then falls back to the name recorded at a console opening.
    """

    def __init__(self, config: ServiceConfig, client: Any | None = None) -> None:
        """``client`` is a DynamoDB client; by default one is created at first use."""
        self._table = config.data_domain_names_table
        self._client = client

    def label(self, namespace_id: str) -> dict[str, str] | None:
        """The names in ``namespace_id``'s record, cut to their lengths; ``None`` when there are none to read."""
        if not self._table:
            return None
        if self._client is None:
            self._client = boto3.client("dynamodb", config=_GATE_CLIENT_CONFIG)
        try:
            item = self._client.get_item(
                TableName=self._table,
                Key={"PK": {"S": f"NS#{namespace_id}"}, "SK": {"S": "METADATA"}},
                ProjectionExpression="#name, displayName, description",
                ExpressionAttributeNames={"#name": "name"},
            ).get("Item")
        except Exception as exc:  # noqa: BLE001 - a name is a label: an unreadable one is no name
            logger.warning("service_namespace_name_unreadable", error=type(exc).__name__)
            return None
        if not isinstance(item, dict):
            return None
        label: dict[str, str] = {}
        for key, limit in _LABEL_KEYS.items():
            value = item.get(key)
            text = value.get("S") if isinstance(value, dict) else None
            if isinstance(text, str) and text.strip():
                label[key] = text[:limit]
        return label or None


class CallGate:
    """Admits a tool call or refuses it, against the principal's items in the shared table.

    Three steps, each fail-closed. The first is :meth:`control`, the other two :meth:`admit`;
    between them the caller checks what the call asks for against what the first returned.

    1. A consistent read of the ``CONTROL`` item. The endpoint serves only when the item
       exists with ``enabled`` true **and** names, as ``verifiedRuntimeArn``, the runtime
       that is deployed now (read from the SSM parameter the stack writes) **and** that
       ARN is this container's own runtime (by the name it was created with). A runtime
       without a control item — a new deployment — and a runtime that replaces another
       are therefore disabled until an operator has put and verified the resource policy
       and enabled it.

       The item also carries the pin, ``namespaces``: a string set of one to
       ``MAX_PINNED_NAMESPACES`` namespace ids. An item without it, or with anything else
       under that name, serves no namespace: every call is refused, whatever it asks
       for. Nothing stands in for a missing pin. The runtime's own role cannot write the
       attribute (it may update ``calls`` and ``expiresAt`` only); an operator sets it
       through the identity provider's initializer (``set-service-identity-namespaces``).

       The item may also carry ``callsPerMinute`` and ``callsPerDay``, which replace the
       configured defaults without a deployment.
    2. A conditional increment of the minute counter, refused at the limit.
    3. The same for the day counter.

    Nothing of the control item is remembered for a decision: a change is in force for the
    next call that reads it. A call that has read the item is carried out under what it
    read, so one that is under way when the pin changes or the identity is disabled runs
    to its end. How long that can be: the tool's own time budget (45 s by default, plus 2 s
    of grace) and, before the tool, the steps that each have their own time-out - the two
    counter writes (about 10 s each at most, ``_GATE_CLIENT_CONFIG``) and then the
    check of the user's token (``coa_mcp.end_user``). Normally those steps take
    milliseconds.

    The one thing kept between calls is for the log, never for a decision: the pin this
    process read last, so that a call which reads another one writes
    ``service_namespace_pin_changed`` with both. A pin changed by the initializer is in
    the initializer's log; one changed by writing the table directly is in no log but this.

    Each increment is one atomic conditional update of one item, so concurrent calls
    never cancel one another: a failed condition always means the limit. Every instance
    of the runtime shares the table, so the limits hold across microVMs. A call refused
    by the day limit has already been counted in its minute; that errs towards refusing.
    Throttling and internal errors of the store are tried again a few times; after that,
    and on any other error, the call is refused: an unattended caller is never served
    unmetered.
    """

    def __init__(
        self,
        config: ServiceConfig,
        client: Any | None = None,
        *,
        ssm_client: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``client`` is a DynamoDB client and ``ssm_client`` an SSM client; by default each is created at first use."""
        self._config = config
        self._client = client
        self._ssm_client = ssm_client
        self._sleep = sleep
        self._clock = clock
        self._deployed: tuple[float, str] | None = None
        self._lock = threading.Lock()
        # For the log only (``_note_pin``): whether this process has read a pin, and which.
        self._pin_noted = False
        self._last_pin: tuple[str, ...] | None = None
        self._pin_lock = threading.Lock()

    def _dynamodb(self) -> Any:
        if self._client is None:
            self._client = boto3.client("dynamodb", config=_GATE_CLIENT_CONFIG)
        return self._client

    def _note_pin(self, pin: tuple[str, ...] | None) -> None:
        """Write a line when the pin just read is not the one this process read last. A record, nothing else.

        ``pin`` is the set of ids, ``()`` for an item without a pin and ``None`` for one that
        is not a set of ids. What is kept here is never read to decide a call. Each process
        writes its own line, and two calls that read on either side of a change at the same
        moment may write it twice.
        """
        with self._pin_lock:
            first, previous = not self._pin_noted, self._last_pin
            self._pin_noted, self._last_pin = True, pin
        if not first and previous != pin:
            logger.warning(
                "service_namespace_pin_changed",
                principal=self._config.principal,
                previous=None if previous is None else list(previous),
                current=None if pin is None else list(pin),
            )

    def _unavailable(self, what: str, exc: Exception) -> ServiceRefusal:
        code = exc.response.get("Error", {}).get("Code", "") if isinstance(exc, ClientError) else ""
        logger.error("service_call_gate_unavailable", step=what, error_code=code or type(exc).__name__)
        return ServiceRefusal("limiter_unavailable", "This service endpoint is temporarily unavailable")

    def _store(self, what: str, call: Callable[[], Any]) -> Any:
        """Run one DynamoDB call; retry what is transient, pass a failed condition on, refuse the rest."""
        for attempt in range(_STORE_ATTEMPTS):
            try:
                return call()
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code == "ConditionalCheckFailedException":
                    raise
                if code in _TRANSIENT_STORE_ERRORS and attempt + 1 < _STORE_ATTEMPTS:
                    self._sleep(_STORE_BACKOFF_S * (attempt + 1) * (0.5 + random.random()))  # noqa: S311
                    continue
                raise self._unavailable(what, exc) from exc
            except BotoCoreError as exc:
                raise self._unavailable(what, exc) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def _deployed_runtime_arn(self) -> str:
        """The ARN of the service runtime as deployed now, from the stack's SSM parameter (cached briefly)."""
        with self._lock:
            now = self._clock()
            if self._deployed is not None and now - self._deployed[0] < _DEPLOYED_RUNTIME_CACHE_S:
                return self._deployed[1]
            try:
                if self._ssm_client is None:
                    self._ssm_client = boto3.client("ssm", config=_GATE_CLIENT_CONFIG)
                value = str(
                    self._ssm_client.get_parameter(Name=self._config.runtime_arn_parameter)["Parameter"]["Value"]
                )
            except (ClientError, BotoCoreError, KeyError) as exc:
                raise self._unavailable("deployed_runtime", exc) from exc
            if not value.strip():
                raise self._unavailable("deployed_runtime", ValueError("empty parameter"))
            self._deployed = (now, value)
            return value

    def _names_this_runtime(self, runtime_arn: str) -> bool:
        """Whether ``runtime_arn`` is an ARN of the runtime this container was created as.

        A container cannot be told its own ARN, but it is told its name, and the id in an
        ARN is ``<name>-<suffix>``. CloudFormation can only replace a runtime under a new
        name (the name is fixed and unique), so a replacement never matches the ARN of the
        runtime it replaces.
        """
        runtime_id = runtime_arn.rsplit(":runtime/", 1)[-1] if ":runtime/" in runtime_arn else ""
        name, _, suffix = runtime_id.rpartition("-")
        return name == self._config.runtime_name and suffix.isalnum()

    def _limit(self, control: dict[str, Any], attribute: str, default: int) -> int:
        raw = control.get(attribute)
        if raw is None:
            return default
        try:
            value = int(raw["N"])
        except (KeyError, TypeError, ValueError) as exc:
            raise self._unavailable("control_limits", exc) from exc
        if value < 1:
            raise self._unavailable("control_limits", ValueError(attribute))
        return value

    def _namespaces(self, control: dict[str, Any]) -> tuple[str, ...]:
        """The pin in the control item, or a refusal: absent and malformed both serve nothing."""
        raw = control.get("namespaces")
        if raw is None:
            self._note_pin(())
            raise ServiceRefusal("no_namespace_pin", NO_NAMESPACE_MESSAGE)
        values = raw.get("SS") if isinstance(raw, dict) and set(raw) == {"SS"} else None
        if (
            not isinstance(values, list)
            or not 1 <= len(values) <= MAX_PINNED_NAMESPACES
            or len(set(values)) != len(values)
            or any(not isinstance(value, str) or not _NAMESPACE_ID.fullmatch(value) for value in values)
        ):
            # The one writer validates what it writes, so this is an item somebody edited by hand.
            logger.error("service_bad_namespace_pin")
            self._note_pin(None)
            raise ServiceRefusal("bad_namespace_pin", NO_NAMESPACE_MESSAGE)
        pin = tuple(sorted(values))
        self._note_pin(pin)
        return pin

    def control(self) -> ServiceControl:
        """Read the control item for one call, or raise :class:`ServiceRefusal`. Counts nothing."""
        partition = {"S": f"SERVICE#{self._config.principal}"}
        response = self._store(
            "control",
            lambda: self._dynamodb().get_item(
                TableName=self._config.table_name,
                Key={"pk": partition, "sk": {"S": _CONTROL_SORT_KEY}},
                ConsistentRead=True,
            ),
        )
        control = response.get("Item")
        if control is None or control.get("enabled") != {"BOOL": True}:
            raise ServiceRefusal("disabled", NOT_ENABLED_MESSAGE)
        deployed = self._deployed_runtime_arn()
        if not self._names_this_runtime(deployed):
            # The stack's parameter names another runtime than this one: this container is a
            # replacement that the stack has not finished putting in place (or the old one being
            # retired). Whatever was verified, it was not this runtime.
            logger.error("service_runtime_is_not_the_deployed_one")
            raise ServiceRefusal("policy_unverified", NOT_ENABLED_MESSAGE)
        if control.get("verifiedRuntimeArn") != {"S": deployed}:
            # Enabled for another runtime than the one deployed now: its policy was never verified.
            logger.error("service_runtime_not_verified")
            raise ServiceRefusal("policy_unverified", NOT_ENABLED_MESSAGE)
        namespaces = self._namespaces(control)
        return ServiceControl(
            namespaces=namespaces,
            labels=_labels(control, namespaces),
            calls_per_minute=self._limit(control, "callsPerMinute", self._config.calls_per_minute),
            calls_per_day=self._limit(control, "callsPerDay", self._config.calls_per_day),
            sealed_only=sealed_only(control),
        )

    def admit(self, control: ServiceControl, now: float | None = None) -> None:
        """Count this call against the limits ``control`` read, or raise :class:`ServiceRefusal`."""
        current = int(time.time() if now is None else now)
        stamp = time.gmtime(current)
        partition = {"S": f"SERVICE#{self._config.principal}"}
        table = self._config.table_name

        def increment(sort_key: str, limit: int, ttl_seconds: int) -> None:
            self._dynamodb().update_item(
                TableName=table,
                Key={"pk": partition, "sk": {"S": sort_key}},
                UpdateExpression="ADD #calls :one SET #expires = :expires",
                ConditionExpression="attribute_not_exists(#calls) OR #calls < :limit",
                ExpressionAttributeNames={"#calls": "calls", "#expires": "expiresAt"},
                ExpressionAttributeValues={
                    ":one": {"N": "1"},
                    ":limit": {"N": str(limit)},
                    ":expires": {"N": str(current + ttl_seconds)},
                },
            )

        steps = (
            (
                "minute",
                time.strftime("MIN#%Y%m%d%H%M", stamp),
                control.calls_per_minute,
                _COUNTER_TTL_MINUTE_S,
                "rate_minute",
            ),
            ("day", time.strftime("DAY#%Y%m%d", stamp), control.calls_per_day, _COUNTER_TTL_DAY_S, "rate_day"),
        )
        for what, sort_key, limit, ttl, reason in steps:
            try:
                self._store(what, functools.partial(increment, sort_key, limit, ttl))
            except ClientError as exc:  # only a failed condition reaches here
                message = (
                    "Rate limit reached; retry in a minute"
                    if reason == "rate_minute"
                    else "Daily call limit reached; try again tomorrow"
                )
                raise ServiceRefusal(reason, message) from exc


class ConcurrencyBound:
    """At most ``limit`` tool calls at once in this process; one over is refused, not queued."""

    def __init__(self, limit: int) -> None:
        """Allow ``limit`` calls at a time."""
        self._limit = limit
        self._active = 0
        self._lock = threading.Lock()

    def __enter__(self) -> ConcurrencyBound:
        """Take a place or raise :class:`ServiceRefusal`."""
        with self._lock:
            if self._active >= self._limit:
                raise ServiceRefusal("busy", "This service endpoint is busy; retry shortly")
            self._active += 1
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Give the place back."""
        with self._lock:
            self._active -= 1


# ── Connections to the identity provider ────────────────────────────────────


def entry_tls_context(ssm_client: Any | None, ca_parameter: str) -> ssl.SSLContext:
    """A context that trusts the entry's CA and nothing else; raises when there is no usable CA.

    The CA is read from its SSM parameter at every call (an AgentCore runtime cannot be
    given a multi-line PEM as a variable), so a replaced CA is picked up without a restart.
    """
    client = ssm_client or boto3.client("ssm")
    pem = str(client.get_parameter(Name=ca_parameter)["Parameter"]["Value"])
    if "-----BEGIN CERTIFICATE-----" not in pem or "PRIVATE KEY" in pem:
        raise ValueError("the CA parameter does not hold a certificate")
    # PROTOCOL_TLS_CLIENT: host name checked, a certificate required, and no trust
    # anchors until they are loaded - so only the CA below is trusted.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cadata=pem)
    if not context.get_ca_certs():
        raise ValueError("the CA parameter holds no CA certificate")
    return context


def no_redirect_opener(context: ssl.SSLContext) -> Any:
    """An opener for https requests under ``context`` that follows no redirect.

    For a request that carries a bearer token in a header: urllib would send the header
    again to wherever a redirect points.
    """

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
            return None

    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _NoRedirect)
