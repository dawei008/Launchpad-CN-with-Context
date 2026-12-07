"""Entry configuration, read once from the environment."""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from .networks import is_internal_address
from .server import Limits

_KIB = 1024
_MIB = 1024 * 1024
_MIN_ADDRESSES_TO_FILL = 10
# See EntryConfig.agentcore_idle_timeout_seconds.
DEFAULT_AGENTCORE_IDLE_TIMEOUT_SECONDS = 780
AGENTCORE_SILENCE_LOSS_SECONDS = 900
API_AUTH_PASSTHROUGH = "passthrough"
API_AUTH_ENTRY_IAM = "entry-iam"
_ORIGIN_RE = re.compile(r"^https://[A-Za-z0-9.\-\[\]:]+$")


class ConfigError(ValueError):
    """The environment does not describe a usable entry."""


@dataclass(frozen=True, slots=True)
class EntryConfig:
    """Everything the entry needs to know at start. Backends that appear later come from SSM, not from here."""

    public_origin: str
    region: str
    listen_host: str = "0.0.0.0"  # noqa: S104 - a container port behind the load balancer
    listen_port: int = 8443

    # TLS material: a Secrets Manager secret ({"certificate", "privateKey"}) or two local files.
    tls_secret_arn: str | None = None
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    allow_plaintext: bool = False

    # Backend discovery (interfaces/entry-contract.md).
    ssm_prefix: str | None = None
    backend_refresh_seconds: float = 60.0
    ca_certificate_parameter: str | None = None
    allow_insecure_backends: bool = False

    # Identity provider inside the VPC and the token rules (docs/cn/interfaces/entry.md, section 6).
    idp_origin: str | None = None
    oidc_issuer: str | None = None
    oidc_jwks_uri: str | None = None
    oidc_internal_jwks_domains: tuple[str, ...] = ()
    # The MCP endpoint: audiences (client ids) of the ID token a person's own MCP client presents.
    oidc_mcp_audiences: tuple[str, ...] = ()
    # The API, the question service and downloads: the audience of the access token the Launchpad console's
    # back end puts on the requests it forwards, the clients such a token may have been issued to, and the
    # addresses it may arrive from (the console host's own). No address: no console token is accepted.
    oidc_console_audience: str | None = None
    oidc_console_authorized_parties: tuple[str, ...] = ()
    oidc_console_addresses: tuple[str, ...] = ()
    # Where the identity provider says whether a console token is still good: its ``userinfo`` endpoint (the
    # ``userinfo_endpoint`` of its discovery document, or the same endpoint at an address inside the VPC).
    oidc_userinfo_url: str | None = None
    # ``False`` (ENTRY_OIDC_ONLINE_CHECK=off): the provider is not asked. For a provider whose ``userinfo``
    # says nothing about a disabled account; a token is then good until it expires.
    oidc_online_check: bool = True

    agentcore_endpoint: str | None = None

    # How /api/ is authenticated (docs/cn/interfaces/api-auth.md). "passthrough": the API has a Lambda authorizer
    # and the client's Authorization header goes through. "entry-iam": the API's methods are AWS_IAM; the entry
    # asks the authorizer itself, signs the call and serves /files/<ticket>.
    api_auth: str = "passthrough"
    # entry-iam: request bodies are held whole while a call is signed and sent. This is the most the entry holds
    # for all /api/ requests in flight together; a request that would go over it is answered 503.
    api_body_budget_bytes: int = 256 * _MIB
    # What one user (the authorizer context's ``sub``) and what one source address may have set aside of that
    # budget at a time; a request over it is answered 429 and takes nothing from the others. 40 MiB is four
    # bodies of the per-request limit - one user can then hold a sixth of the budget, not all of it. An address
    # gets twice a user's share, because several users can sit behind one (an office's NAT).
    api_body_user_share_bytes: int = 40 * _MIB
    # A write (POST, PUT, PATCH, DELETE) whose client goes away is carried through to the API's answer. Such
    # a request no longer occupies a connection, so the connection caps do not bound how many there are: these
    # do, in total and per source address. Beyond them a write is dropped with its client, as a read is.
    api_detached_writes: int = 128
    api_detached_writes_per_address: int = 16
    # When the entry stops: how long writes still going on without their client are given to finish before
    # the outgoing connections are closed under them.
    api_detached_drain_seconds: float = 5.0
    # When the entry stops: the wait the HTTP library applies to requests of clients that are still connected.
    # It applies it TWICE per connection (aiohttp 3.14, RequestHandler.shutdown): it waits this long for the
    # handler to finish, then marks the request's body stream as cancelled - which stops only a handler that is
    # reading its body - waits this long again, and only then cancels the handler. A request that is waiting
    # for the authorizer, the API or a stream therefore holds the stop for twice this value. The library's
    # default is 60 s; a Fargate task has 30 s between SIGTERM and SIGKILL (the task definition sets no stop
    # timeout), so with that default the entry would never reach its own cleanup while any request is in
    # progress. 2 x this + the wait above must stay inside those 30 s: 2 x 10 + 5 = 25.
    # Zero is refused: to the library it means "no limit", the opposite of what it means for the wait above.
    shutdown_timeout_seconds: float = 10.0
    api_body_address_share_bytes: int = 80 * _MIB
    lambda_endpoint: str | None = None
    # Tests only: scheme://host:port the API call is sent to instead of the invoke URL's own host. The request is
    # still built and signed for the invoke URL.
    api_connect_url: str | None = None
    authorizer_timeout_seconds: float = 10.0
    download_self_test_retry_seconds: float = 60.0

    # Public files: an S3 bucket mirrored to site_dir, or a local directory served as is.
    site_bucket: str | None = None
    site_prefix: str = ""
    site_dir: str = "/tmp/coa-entry-site"  # noqa: S108 - the task's only writable path
    site_local_dir: str | None = None
    site_refresh_seconds: float = 30.0

    max_agentcore_body_bytes: int = 1 * _MIB
    # The most the entry holds for all /agentcore/ request bodies in flight together (a body is kept until its
    # answer has ended); a request that would go over it is answered 503. Real bodies are a question or an MCP
    # call of a few hundred bytes to a few KiB, so this is room for thousands of answers at once.
    agentcore_body_budget_bytes: int = 64 * _MIB
    # As for /api/: four bodies of the per-request limit per user (several hundred real questions, which are
    # a few KiB), twice that per source address.
    agentcore_body_user_share_bytes: int = 4 * _MIB
    agentcore_body_address_share_bytes: int = 8 * _MIB
    max_api_body_bytes: int = 10 * _MIB
    # /idp/ is public and a chunked body is collected before it is forwarded, so this is what every
    # unauthenticated connection can make the entry hold. The largest body in the identity provider's flows the
    # entry forwards is about 1.5 KiB (measured: account page 1484 bytes, token requests up to 727).
    max_idp_body_bytes: int = 64 * _KIB
    # Submissions of the identity provider's registration form (an application for an account) the entry
    # forwards within one window: from one source address, and from all of them together (applications.py).
    registration_per_address: int = 10
    registration_total: int = 60
    registration_window_seconds: float = 3600.0
    agentcore_connect_timeout_seconds: float = 5.0
    # How often an invocation that AgentCore refuses with its retryable conflict (409
    # RetryableConflictException: the session is being provisioned or torn down) is sent again before the
    # refusal is passed on. 0: never. See agentcore.py.
    agentcore_conflict_retries: int = 4
    # For how long after an answer began (200, an event stream) and ended before its first byte the entry
    # keeps sending the invocation again, when it only reads, to get it answered by the session's new
    # environment. 0: never; the client gets the error in the stream at once. See agentcore.py, "An answer that
    # ends before its first byte".
    agentcore_cut_resend_seconds: float = 30.0
    # How long a runtime's answer may be silent before the entry ends it and tells the client. AgentCore gives
    # up on an invocation that has been silent for somewhere between 780 s and 900 s and does NOT tell the
    # caller (measured: a write after 783 s of silence arrived, one after 903 s was lost, the client's
    # connection stayed open and silent). 780 s is the longest silence measured to survive, so it is the
    # latest moment at which the entry still knows the stream is alive; 900 s or more is refused at start.
    agentcore_idle_timeout_seconds: float = 780.0
    api_timeout_seconds: float = 35.0
    idp_timeout_seconds: float = 30.0

    # Listener (server.py) and request-body deadlines.
    tls_handshake_timeout_seconds: float = 10.0
    header_timeout_seconds: float = 10.0
    keepalive_timeout_seconds: float = 60.0
    body_idle_timeout_seconds: float = 15.0
    body_timeout_seconds: float = 120.0
    body_min_bytes_per_second: float = 512.0
    body_rate_grace_seconds: float = 5.0
    send_stall_timeout_seconds: float = 30.0
    stall_eviction_grace_seconds: float = 2.0
    max_connections: int = 2000
    max_connections_per_address: int = 50
    reserved_internal_connections: int = 16
    # Source addresses that carry many users at once (ENTRY_SHARED_ADDRESSES): the Launchpad console's
    # host, from which every console user's request reaches the entry. Each may hold half of every total
    # that is otherwise shared out per address (networks.SHARED_ADDRESS_FRACTION).
    shared_addresses: tuple[str, ...] = ()

    @property
    def limits(self) -> Limits:
        """The listener's limits."""
        return Limits(
            tls_handshake_timeout=self.tls_handshake_timeout_seconds,
            header_timeout=self.header_timeout_seconds,
            keepalive_timeout=self.keepalive_timeout_seconds,
            max_connections=self.max_connections,
            max_connections_per_address=self.max_connections_per_address,
            shared_addresses=frozenset(self.shared_addresses),
            reserved_for_internal=self.reserved_internal_connections,
            send_stall_timeout=self.send_stall_timeout_seconds,
            stall_eviction_grace=self.stall_eviction_grace_seconds,
        )

    @property
    def public_host(self) -> str:
        """``host[:port]`` of the public origin, as browsers send it in ``Host``."""
        return urlsplit(self.public_origin).netloc

    @property
    def public_port(self) -> int:
        """Port of the public origin."""
        return urlsplit(self.public_origin).port or 443

    def parameter_name(self, leaf: str) -> str | None:
        """Full SSM name of one of the entry's backend parameters, or ``None`` without a prefix."""
        return f"{self.ssm_prefix}/{leaf}" if self.ssm_prefix else None


def _flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _on_or_off(env: Mapping[str, str], name: str, *, default: bool) -> bool:
    """``on`` or ``off``, nothing else: a typo must not switch a check off."""
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw not in {"on", "off"}:
        raise ConfigError(f"{name} must be 'on' or 'off'")
    return raw == "on"


def _number(env: Mapping[str, str], name: str, default: float, *, minimum: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not math.isfinite(value):
        # "nan" compares false with everything and would pass every bound; "inf" is no limit at all.
        raise ConfigError(f"{name} must be a finite number")
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum:g}")
    return value


def _words(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    return tuple(part for part in re.split(r"[,\s]+", env.get(name, "")) if part)


def _addresses(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    """IP address literals, in the spelling the listener sees a peer in; anything else stops the entry."""
    found: list[str] = []
    for word in _words(env, name):
        try:
            address = str(ipaddress.ip_address(word))
        except ValueError:
            raise ConfigError(f"{name} must be IP addresses separated by commas or spaces, got {word!r}") from None
        if address != word:
            # "010.1.2.3" or an IPv6 address written long: it would never equal the peer's address as text.
            raise ConfigError(f"{name}: write {word!r} as {address!r}")
        if address not in found:
            found.append(address)
    return tuple(found)


def _optional(env: Mapping[str, str], name: str) -> str | None:
    return env.get(name, "").strip() or None


def load_config(env: Mapping[str, str]) -> EntryConfig:
    """Build the configuration from environment variables; raise ``ConfigError`` on anything unusable."""
    origin = env.get("ENTRY_PUBLIC_ORIGIN", "").strip().rstrip("/")
    if not _ORIGIN_RE.fullmatch(origin):
        raise ConfigError("ENTRY_PUBLIC_ORIGIN must look like https://<host>:<port>")
    region = env.get("AWS_REGION", "").strip() or env.get("AWS_DEFAULT_REGION", "").strip()
    if not region:
        raise ConfigError("AWS_REGION is required")

    prefix = _optional(env, "ENTRY_SSM_PREFIX")
    if prefix and (not prefix.startswith("/") or prefix.endswith("/")):
        raise ConfigError("ENTRY_SSM_PREFIX must start with '/' and not end with one")

    config = EntryConfig(
        public_origin=origin,
        region=region,
        listen_host=env.get("ENTRY_LISTEN_HOST", "0.0.0.0"),  # noqa: S104
        listen_port=int(_number(env, "ENTRY_LISTEN_PORT", 8443, minimum=1)),
        tls_secret_arn=_optional(env, "ENTRY_TLS_SECRET_ARN"),
        tls_cert_file=_optional(env, "ENTRY_TLS_CERT_FILE"),
        tls_key_file=_optional(env, "ENTRY_TLS_KEY_FILE"),
        allow_plaintext=_flag(env, "ENTRY_ALLOW_PLAINTEXT"),
        ssm_prefix=prefix,
        backend_refresh_seconds=_number(env, "ENTRY_BACKEND_REFRESH_SECONDS", 60, minimum=1),
        ca_certificate_parameter=_optional(env, "ENTRY_CA_CERTIFICATE_PARAMETER"),
        allow_insecure_backends=_flag(env, "ENTRY_ALLOW_INSECURE_BACKENDS"),
        idp_origin=(_optional(env, "ENTRY_IDP_ORIGIN") or "").rstrip("/") or None,
        oidc_issuer=_optional(env, "ENTRY_OIDC_ISSUER"),
        oidc_jwks_uri=_optional(env, "ENTRY_OIDC_JWKS_URI"),
        oidc_internal_jwks_domains=_words(env, "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS"),
        oidc_mcp_audiences=_words(env, "ENTRY_OIDC_MCP_AUDIENCES"),
        oidc_console_audience=_optional(env, "ENTRY_OIDC_CONSOLE_AUDIENCE"),
        oidc_console_authorized_parties=_words(env, "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES"),
        oidc_console_addresses=_addresses(env, "ENTRY_OIDC_CONSOLE_ADDRESSES"),
        oidc_userinfo_url=_optional(env, "ENTRY_OIDC_USERINFO_URL"),
        oidc_online_check=_on_or_off(env, "ENTRY_OIDC_ONLINE_CHECK", default=True),
        agentcore_endpoint=(_optional(env, "ENTRY_AGENTCORE_ENDPOINT") or "").rstrip("/") or None,
        api_auth=env.get("ENTRY_API_AUTH", API_AUTH_PASSTHROUGH),
        api_body_budget_bytes=int(_number(env, "ENTRY_API_BODY_BUDGET_BYTES", 256 * _MIB, minimum=1)),
        api_body_user_share_bytes=int(_number(env, "ENTRY_API_BODY_USER_SHARE_BYTES", 40 * _MIB, minimum=1)),
        api_detached_writes=int(_number(env, "ENTRY_API_DETACHED_WRITES", 128, minimum=0)),
        api_detached_writes_per_address=int(_number(env, "ENTRY_API_DETACHED_WRITES_PER_ADDRESS", 16, minimum=0)),
        api_detached_drain_seconds=_number(env, "ENTRY_API_DETACHED_DRAIN_SECONDS", 5, minimum=0),
        shutdown_timeout_seconds=_number(env, "ENTRY_SHUTDOWN_TIMEOUT_SECONDS", 10, minimum=0.1),
        api_body_address_share_bytes=int(_number(env, "ENTRY_API_BODY_ADDRESS_SHARE_BYTES", 80 * _MIB, minimum=1)),
        lambda_endpoint=(_optional(env, "ENTRY_LAMBDA_ENDPOINT") or "").rstrip("/") or None,
        api_connect_url=(_optional(env, "ENTRY_API_CONNECT_URL") or "").rstrip("/") or None,
        authorizer_timeout_seconds=_number(env, "ENTRY_AUTHORIZER_TIMEOUT_SECONDS", 10, minimum=1),
        download_self_test_retry_seconds=_number(env, "ENTRY_DOWNLOAD_SELF_TEST_RETRY_SECONDS", 60, minimum=1),
        site_bucket=_optional(env, "ENTRY_SITE_BUCKET"),
        site_prefix=env.get("ENTRY_SITE_PREFIX", "").strip().strip("/"),
        site_dir=env.get("ENTRY_SITE_DIR", "").strip() or "/tmp/coa-entry-site",  # noqa: S108
        site_local_dir=_optional(env, "ENTRY_SITE_LOCAL_DIR"),
        site_refresh_seconds=_number(env, "ENTRY_SITE_REFRESH_SECONDS", 30, minimum=1),
        max_agentcore_body_bytes=int(_number(env, "ENTRY_MAX_AGENTCORE_BODY_BYTES", 1 * _MIB, minimum=1)),
        agentcore_body_budget_bytes=int(_number(env, "ENTRY_AGENTCORE_BODY_BUDGET_BYTES", 64 * _MIB, minimum=1)),
        agentcore_body_user_share_bytes=int(_number(env, "ENTRY_AGENTCORE_BODY_USER_SHARE_BYTES", 4 * _MIB, minimum=1)),
        agentcore_body_address_share_bytes=int(
            _number(env, "ENTRY_AGENTCORE_BODY_ADDRESS_SHARE_BYTES", 8 * _MIB, minimum=1)
        ),
        max_api_body_bytes=int(_number(env, "ENTRY_MAX_API_BODY_BYTES", 10 * _MIB, minimum=1)),
        max_idp_body_bytes=int(_number(env, "ENTRY_MAX_IDP_BODY_BYTES", 64 * _KIB, minimum=1)),
        registration_per_address=int(_number(env, "ENTRY_REGISTRATION_PER_ADDRESS", 10, minimum=1)),
        registration_total=int(_number(env, "ENTRY_REGISTRATION_TOTAL", 60, minimum=1)),
        registration_window_seconds=_number(env, "ENTRY_REGISTRATION_WINDOW_SECONDS", 3600, minimum=1),
        agentcore_connect_timeout_seconds=_number(env, "ENTRY_AGENTCORE_CONNECT_TIMEOUT_SECONDS", 5, minimum=0.1),
        agentcore_conflict_retries=int(_number(env, "ENTRY_AGENTCORE_CONFLICT_RETRIES", 4, minimum=0)),
        agentcore_cut_resend_seconds=_number(env, "ENTRY_AGENTCORE_CUT_RESEND_SECONDS", 30, minimum=0),
        agentcore_idle_timeout_seconds=_number(
            env, "ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS", DEFAULT_AGENTCORE_IDLE_TIMEOUT_SECONDS, minimum=1
        ),
        api_timeout_seconds=_number(env, "ENTRY_API_TIMEOUT_SECONDS", 35, minimum=1),
        idp_timeout_seconds=_number(env, "ENTRY_IDP_TIMEOUT_SECONDS", 30, minimum=1),
        tls_handshake_timeout_seconds=_number(env, "ENTRY_TLS_HANDSHAKE_TIMEOUT_SECONDS", 10, minimum=0.1),
        header_timeout_seconds=_number(env, "ENTRY_HEADER_TIMEOUT_SECONDS", 10, minimum=0.1),
        keepalive_timeout_seconds=_number(env, "ENTRY_KEEPALIVE_TIMEOUT_SECONDS", 60, minimum=0.1),
        body_idle_timeout_seconds=_number(env, "ENTRY_BODY_IDLE_TIMEOUT_SECONDS", 15, minimum=0.1),
        body_timeout_seconds=_number(env, "ENTRY_BODY_TIMEOUT_SECONDS", 120, minimum=0.1),
        body_min_bytes_per_second=_number(env, "ENTRY_BODY_MIN_BYTES_PER_SECOND", 512, minimum=0),
        body_rate_grace_seconds=_number(env, "ENTRY_BODY_RATE_GRACE_SECONDS", 5, minimum=0.1),
        send_stall_timeout_seconds=_number(env, "ENTRY_SEND_STALL_TIMEOUT_SECONDS", 30, minimum=0.1),
        stall_eviction_grace_seconds=_number(env, "ENTRY_STALL_EVICTION_GRACE_SECONDS", 2, minimum=0.1),
        max_connections=int(_number(env, "ENTRY_MAX_CONNECTIONS", 2000, minimum=1)),
        max_connections_per_address=int(_number(env, "ENTRY_MAX_CONNECTIONS_PER_ADDRESS", 50, minimum=1)),
        reserved_internal_connections=int(_number(env, "ENTRY_RESERVED_INTERNAL_CONNECTIONS", 16, minimum=0)),
        shared_addresses=_addresses(env, "ENTRY_SHARED_ADDRESSES"),
    )
    _validate(config)
    return config


def _validate(config: EntryConfig) -> None:
    has_files = bool(config.tls_cert_file and config.tls_key_file)
    if bool(config.tls_cert_file) != bool(config.tls_key_file):
        raise ConfigError("ENTRY_TLS_CERT_FILE and ENTRY_TLS_KEY_FILE must be set together")
    if config.tls_secret_arn and has_files:
        raise ConfigError("Set either ENTRY_TLS_SECRET_ARN or the two ENTRY_TLS_*_FILE variables, not both")
    if not (config.tls_secret_arn or has_files or config.allow_plaintext):
        raise ConfigError("No TLS material: set ENTRY_TLS_SECRET_ARN (or ENTRY_TLS_CERT_FILE and ENTRY_TLS_KEY_FILE)")

    # Filling the total must take many source addresses, and the reserve must leave room for everybody else.
    if config.max_connections_per_address * _MIN_ADDRESSES_TO_FILL > config.max_connections:
        raise ConfigError(
            f"ENTRY_MAX_CONNECTIONS_PER_ADDRESS must be at most 1/{_MIN_ADDRESSES_TO_FILL} of ENTRY_MAX_CONNECTIONS"
        )
    if config.reserved_internal_connections * 2 > config.max_connections:
        raise ConfigError("ENTRY_RESERVED_INTERNAL_CONNECTIONS must be at most half of ENTRY_MAX_CONNECTIONS")

    audiences = bool(config.oidc_mcp_audiences) or bool(config.oidc_console_audience)
    oidc = (config.oidc_issuer, config.oidc_jwks_uri, audiences)
    if any(oidc) and not all(oidc):
        raise ConfigError(
            "ENTRY_OIDC_ISSUER and ENTRY_OIDC_JWKS_URI must be set together with ENTRY_OIDC_MCP_AUDIENCES or "
            "ENTRY_OIDC_CONSOLE_AUDIENCE"
        )
    console = (config.oidc_console_audience, config.oidc_console_authorized_parties)
    if any(console) and not all(console):
        raise ConfigError(
            "ENTRY_OIDC_CONSOLE_AUDIENCE and ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES must be set together: the "
            "audience alone does not say which client's tokens are the console's"
        )
    if config.oidc_console_addresses and not config.oidc_console_audience:
        raise ConfigError("ENTRY_OIDC_CONSOLE_ADDRESSES needs ENTRY_OIDC_CONSOLE_AUDIENCE")
    if config.oidc_console_audience and config.oidc_console_audience in config.oidc_mcp_audiences:
        # Then a token of a person's MCP client would be a console token, and the reverse.
        raise ConfigError("ENTRY_OIDC_CONSOLE_AUDIENCE must not be one of ENTRY_OIDC_MCP_AUDIENCES")
    if config.oidc_console_audience and config.oidc_online_check and not config.oidc_userinfo_url:
        raise ConfigError(
            "ENTRY_OIDC_CONSOLE_AUDIENCE needs ENTRY_OIDC_USERINFO_URL: every console token is confirmed with the "
            "identity provider. For a provider that cannot be asked, say so with ENTRY_OIDC_ONLINE_CHECK=off"
        )
    if config.oidc_userinfo_url and not _jwks_uri_is_acceptable(
        config.oidc_userinfo_url, config.oidc_internal_jwks_domains
    ):
        raise ConfigError(
            "ENTRY_OIDC_USERINFO_URL must be https, or plain http to an internal host (the rule of "
            "ENTRY_OIDC_JWKS_URI): a user's token is not sent in clear text anywhere else"
        )
    if config.oidc_issuer and config.oidc_issuer.endswith("/"):
        raise ConfigError("ENTRY_OIDC_ISSUER must not end with '/': it is compared with the token's iss as a string")

    for name, value in (("ENTRY_IDP_ORIGIN", config.idp_origin), ("ENTRY_OIDC_JWKS_URI", config.oidc_jwks_uri)):
        if value and urlsplit(value).scheme not in {"http", "https"}:
            raise ConfigError(f"{name} must be an http(s) URL")
    if config.oidc_jwks_uri and not _jwks_uri_is_acceptable(config.oidc_jwks_uri, config.oidc_internal_jwks_domains):
        raise ConfigError(
            "ENTRY_OIDC_JWKS_URI must be https, or plain http to an internal host (localhost, a private address, "
            "or a name under ENTRY_OIDC_INTERNAL_JWKS_DOMAINS): signing keys are not fetched in clear text from "
            "anywhere else"
        )
    if config.agentcore_endpoint:
        scheme = urlsplit(config.agentcore_endpoint).scheme
        if scheme != "https" and not (scheme == "http" and config.allow_insecure_backends):
            raise ConfigError("ENTRY_AGENTCORE_ENDPOINT must be an https URL")
    if config.agentcore_cut_resend_seconds > 120:
        # A new environment answers within 20 s of the old one's end; far beyond that nothing is coming.
        raise ConfigError("ENTRY_AGENTCORE_CUT_RESEND_SECONDS must be at most 120")
    if config.agentcore_idle_timeout_seconds >= AGENTCORE_SILENCE_LOSS_SECONDS:
        raise ConfigError(
            f"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS must be below {AGENTCORE_SILENCE_LOSS_SECONDS}: after that much "
            "silence AgentCore has already dropped the invocation without telling the caller, and the entry could "
            f"no longer end the stream with an error (default {DEFAULT_AGENTCORE_IDLE_TIMEOUT_SECONDS})"
        )
    if config.api_auth not in (API_AUTH_PASSTHROUGH, API_AUTH_ENTRY_IAM):
        # No guessing and no trimming: a typo must not silently select the mode without authentication by the entry.
        raise ConfigError(f"ENTRY_API_AUTH must be '{API_AUTH_PASSTHROUGH}' or '{API_AUTH_ENTRY_IAM}'")
    for name, one_body, user_share, address_share, budget in (
        (
            "API",
            config.max_api_body_bytes,
            config.api_body_user_share_bytes,
            config.api_body_address_share_bytes,
            config.api_body_budget_bytes,
        ),
        (
            "AGENTCORE",
            config.max_agentcore_body_bytes,
            config.agentcore_body_user_share_bytes,
            config.agentcore_body_address_share_bytes,
            config.agentcore_body_budget_bytes,
        ),
    ):
        # A single request must always fit an empty budget and an empty share, and an address is never
        # allowed less than one of the users behind it. (A share above the budget is allowed: it switches the
        # per-caller bound off, which is an operator's choice to make.)
        if budget < one_body:
            raise ConfigError(f"ENTRY_{name}_BODY_BUDGET_BYTES must be at least ENTRY_MAX_{name}_BODY_BYTES")
        if not one_body <= user_share <= address_share:
            raise ConfigError(
                f"ENTRY_MAX_{name}_BODY_BYTES <= ENTRY_{name}_BODY_USER_SHARE_BYTES <= "
                f"ENTRY_{name}_BODY_ADDRESS_SHARE_BYTES must hold"
            )
    if config.lambda_endpoint:
        scheme = urlsplit(config.lambda_endpoint).scheme
        if scheme != "https" and not (scheme == "http" and config.allow_insecure_backends):
            raise ConfigError("ENTRY_LAMBDA_ENDPOINT must be an https URL")
    if config.api_connect_url and not config.allow_insecure_backends:
        raise ConfigError("ENTRY_API_CONNECT_URL is a test-only setting (it needs ENTRY_ALLOW_INSECURE_BACKENDS)")
    if config.site_bucket and config.site_local_dir:
        raise ConfigError("Set either ENTRY_SITE_BUCKET or ENTRY_SITE_LOCAL_DIR, not both")


def _jwks_uri_is_acceptable(uri: str, internal_domains: tuple[str, ...]) -> bool:
    """Same rule as ``coa_common.auth`` applies to its verifiers: clear-text key fetches only inside the VPC."""
    parts = urlsplit(uri)
    if parts.scheme == "https":
        return True
    host = (parts.hostname or "").lower().rstrip(".")  # a fully qualified name, as the shared library reads it
    if parts.scheme != "http" or not host:
        return False
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return any(
            host == domain.lower().strip(".") or host.endswith("." + domain.lower().strip("."))
            for domain in internal_domains
            if domain.strip(".")
        )
    return is_internal_address(host)
