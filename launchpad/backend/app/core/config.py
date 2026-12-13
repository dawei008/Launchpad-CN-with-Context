"""Application settings.

Sources, in ascending precedence: defaults < config/launchpad.yaml < environment
< init kwargs. `config/launchpad.yaml` is written by the bootstrap script
with real resource ARNs; before bootstrap the defaults keep the app
runnable locally.
"""

import logging
import re
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from app.core.features import FEATURES, RETIRED_FEATURES
from app.core.naming import ENV_NAME_PATTERN, validate_env_name

# `schemas.model_catalog.MIN_MODEL_MAX_TOKENS`; that package imports this module, so the
# value is a literal here (tests/test_settings_eval.py pins equality).
_CN_MIN_MODEL_MAX_TOKENS = 256

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_FILE = REPO_ROOT / "config" / "launchpad.yaml"
DATA_DIR = REPO_ROOT / "data"


def load_yaml_config(path: Path = CONFIG_FILE) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


class _YamlSource(PydanticBaseSettingsSource):
    def __call__(self) -> dict[str, Any]:
        # Late-bind CONFIG_FILE so tests can repoint it.
        return load_yaml_config(CONFIG_FILE)

    def get_field_value(self, field, field_name):  # pragma: no cover - unused hook
        return None, field_name, False


def parse_backoff_seconds(value: str | float | int | None) -> tuple[float, ...]:
    """``"5,15"`` → ``(5.0, 15.0)`` — the comma-separated wait list of
    ``eval_transient_retry_backoff_seconds`` (a bare number is one entry; ``"0"`` means
    retry at once). Every entry must be a non-negative number; the list may not be empty."""
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError("eval_transient_retry_backoff_seconds must list at least one wait "
                         "in seconds (e.g. \"5,15\"; \"0\" retries at once)")
    waits: list[float] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ValueError("eval_transient_retry_backoff_seconds has an empty entry")
        try:
            wait = float(part)
        except ValueError as exc:
            raise ValueError(
                f"eval_transient_retry_backoff_seconds entry {part!r} is not a number") from exc
        if wait < 0 or wait != wait or wait == float("inf"):
            raise ValueError(
                f"eval_transient_retry_backoff_seconds entry {part!r} must be ≥ 0 seconds")
        waits.append(wait)
    return tuple(waits)


# PutRetentionPolicy accepts exactly these values (plus 0 = "do not set one" here).
LOG_RETENTION_DAYS_ALLOWED: frozenset[int] = frozenset({
    0, 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192,
    2557, 2922, 3288, 3653,
})


ADMIN_PASSWORD_MIN_LENGTH = 20
ADMIN_PASSWORD_MIN_DISTINCT = 8


def admin_password_problem(password: str, username: str) -> str | None:
    """Why `password` is not acceptable for the built-in administrator in production, or
    None. The rules describe a generated secret, not a memorable one: at least
    `ADMIN_PASSWORD_MIN_LENGTH` characters, at least `ADMIN_PASSWORD_MIN_DISTINCT`
    different ones, two kinds of characters (so not all digits or one repeated word of
    letters), and not built around the account name. An empty password is "no gate" and
    is judged elsewhere. The message never contains the password."""
    if not password:
        return None
    if len(password) < ADMIN_PASSWORD_MIN_LENGTH:
        return f"it has fewer than {ADMIN_PASSWORD_MIN_LENGTH} characters"
    if len(set(password)) < ADMIN_PASSWORD_MIN_DISTINCT:
        return f"it uses fewer than {ADMIN_PASSWORD_MIN_DISTINCT} different characters"
    kinds = sum((
        any(c.islower() for c in password), any(c.isupper() for c in password),
        any(c.isdigit() for c in password), any(not c.isalnum() for c in password),
    ))
    if kinds < 2:
        return "it uses only one kind of character (letters of one case, or only digits)"
    if username.strip() and username.strip().lower() in password.lower():
        return "it contains the administrator's user name"
    return None


# The built-in (break-glass) administrator's user name — the one local account of the
# console, never a `users` row. Deliberately NOT `admin`: the identity provider's first
# administrator is called `admin`, signs in through unified sign-in like everyone else and
# gets the console account `admin`; a built-in account of the same name would take that
# name and push the person to `admin-2`. Everything that names the built-in administrator
# — this default, the host's env file, the scripts, the acceptance drivers — uses this
# one name, and there is no alias.
BUILTIN_ADMIN_USERNAME = "local-admin"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LAUNCHPAD_", extra="ignore")

    app_name: str = "AgentCore Launchpad"
    region: str = "cn-northwest-1"
    # the environment's name — REQUIRED, no default. "t1" makes every fixed
    # `launchpad-*` name end in `-t1` (app/core/naming.py::resource_name). The unsuffixed
    # names belong to a frozen environment that shares the account, so there is no
    # "empty means default": without LAUNCHPAD_ENV_NAME (or `env_name` in launchpad.yaml)
    # the settings do not load and the process does not start. The CDK app
    # (`-c env_name=t1`) and the EC2 template (parameter `EnvName`) share this exact
    # pattern; the EC2 host writes LAUNCHPAD_ENV_NAME into /etc/launchpad/env.
    env_name: str = Field(pattern=ENV_NAME_PATTERN)
    # Console modules this deployment exposes (GET /api/capabilities). Default = the
    # kept module set; a subset hides modules from navigation and routing.
    features: list[str] = list(FEATURES)
    # The IANA zone every API time is returned in and
    # the console shows (GET /api/capabilities.display_timezone). Storage stays UTC; the
    # API serialises the same instant with this zone's offset (app/core/display_time.py).
    display_timezone: str = "Asia/Shanghai"
    # --- self-hosted Policy ----------------------------------------------------
    # Retention of `policy_decisions` rows (the audit's system of record); CloudWatch
    # keeps the 90-day cross-check.
    policy_decisions_keep_days: int = 30
    # `record_decision` prunes expired rows every N writes (plus every `GET /audit`), so
    # an un-audited workspace cannot grow unbounded; 0 disables the write-side prune.
    policy_decisions_prune_every: int = 500
    # Per-user principal + Gateway interceptor + Dogwood engine (contracts:
    # docs/cn/interfaces/policy-principal-contracts.md).
    # Global kill switch: nothing of it (token
    # mint, `_meta` injection, interceptor attach, engine calls) is active unless this AND
    # the workspace's `policy_settings.gateway_interceptor` are on. Off = byte-identical.
    policy_gateway_interceptor: bool = False
    # Contract I1: the hub's principal-token signing key — an ECC_NIST_P256
    # SIGN_VERIFY KMS key (id, ARN or alias) in the hub's account; only the hub role may Sign.
    # Empty = no token can be minted (`principal_token.PrincipalTokenUnavailable`).
    policy_principal_kms_key_id: str = ""
    # What the hub needs to compose the I3 gateway bundle after an engine install
    # (`services/policy_gateway_publish.py`) — the engine shards' private endpoints
    # (`<ip>:<port>`, one per shard) and the hub's own role ARN (the interceptor's hub caller).
    # Both empty (the default) = the hub never writes a gateway bundle (the deployment sets them).
    policy_engine_endpoints: list[str] = Field(default_factory=list)
    policy_hub_role_arn: str = ""
    # Where the interceptor function is attached to the network: two private subnets and one
    # security group, by id — the host stack's PolicySubnetIds and
    # PolicyInterceptorSecurityGroupId outputs, written by the deployment
    # (scripts/deploy_cn.py `policy_settings`; scripts/host_interceptor_network.py for a host
    # that is already running). Nothing is looked up by name or tag: the subnets may be the
    # operator's own and carry none of ours. Without both, the `policy-interceptor`
    # bootstrap stage creates and changes no function (`policy_interceptor.configured_network`).
    policy_interceptor_subnet_ids: list[str] = Field(default_factory=list)
    policy_interceptor_security_group_id: str = ""
    # The CloudWatch mirror of `policy_decisions` (services/policy_audit.py).
    # `enabled=False` keeps decisions in the ledger only; the batch/flush/queue knobs bound
    # the background sink (≤ batch_size events or ≤ flush_s seconds per put_log_events,
    # queue_max events buffered before the sink drops with a WARN).
    policy_audit_enabled: bool = True
    policy_audit_batch_size: int = Field(default=100, ge=1, le=10000)
    policy_audit_flush_s: float = Field(default=1.0, gt=0, le=60)
    policy_audit_queue_max: int = Field(default=5000, ge=1, le=1_000_000)
    # There is no knob for what an EMPTY applicable ACTIVE set means: an attached engine with
    # no matching permit denies the tool call (Cedar's default-deny), and the gateway bundle
    # carries the constant `empty_set_decision: "deny"`.
    @field_validator("env_name")
    @classmethod
    def _env_name_not_reserved(cls, value: str) -> str:
        # The regex above is what the other two layers share; the reserved name ("kb")
        # is a rule a regex cannot carry through pydantic.
        return validate_env_name(value)

    @field_validator("display_timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # noqa: PLC0415

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"display_timezone: unknown IANA time zone {value!r}") from exc
        return value

    @field_validator("features")
    @classmethod
    def _known_features(cls, value: list[str]) -> list[str]:
        retired = [f for f in value if f in RETIRED_FEATURES]
        if retired:
            logging.getLogger("launchpad.config").warning(
                "features: %s no longer exist in this release and are ignored; remove them "
                "from LAUNCHPAD_FEATURES / the features list of the config", ", ".join(retired),
            )
        value = [f for f in value if f not in RETIRED_FEATURES]
        unknown = [f for f in value if f not in FEATURES]
        if unknown:
            raise ValueError(
                f"unknown features: {', '.join(unknown)} (allowed: {', '.join(FEATURES)})"
            )
        return value

    database_url: str = f"sqlite:///{DATA_DIR / 'launchpad.db'}"
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]

    # Where a browser reaches this console (scheme + host [+ port], no path).
    # Feeds the as_user (3LO) OAuth return URL below; the dev default matches
    # the vite dev server the CORS default already trusts.
    public_base_url: str = "http://localhost:5173"
    # The exact page AgentCore Identity redirects to after IdP consent. Empty =
    # derived as {public_base_url}/auth/return; set explicitly only behind a
    # path-rewriting proxy. Deployers inject it as LAUNCHPAD_OAUTH_RETURN_URL
    # and allow-list it on the agent's workload identity (deployer/return_url.py).
    oauth_return_url: str = ""

    def resolved_oauth_return_url(self) -> str:
        return self.oauth_return_url or f"{self.public_base_url.rstrip('/')}/auth/return"

    # `start.py` exports LAUNCHPAD_RUN_MODE for its children; this field
    # consumes it. The security posture keys off this single
    # value instead of each control guessing at production-ness on its own:
    # secure cookies + HSTS (see routers.auth.cookie_secure) and the create_app()
    # open-console assertion.
    run_mode: Literal["dev", "prod"] = "dev"

    # Optional local operator gate for the console. This remains independent
    # from the public /v1 API-key surface.
    # `auth_username`/`auth_password` describe the built-in admin, which is
    # config-driven only (never a `users` row) so it can never be locked out
    # from the console. Its name is `BUILTIN_ADMIN_USERNAME`; a production process
    # accepts no other (`main._assert_production_admin_has_its_name`). The setting
    # exists for local development and the hermetic suite.
    auth_username: str = Field(default=BUILTIN_ADMIN_USERNAME, min_length=1, max_length=64)
    auth_password: SecretStr | None = None
    # Effective value is `auth_cookie_secure or run_mode == "prod"` — read it
    # through `routers.auth.cookie_secure()`, never directly, so prod is secure
    # by default while yaml can still force it on in dev.
    auth_cookie_secure: bool = False
    # Absolute lifetime of a console session cookie. The cookie carries its own signed
    # expiry and is NOT refreshed on activity, so this is a hard ceiling rather than an
    # idle timeout; an account's session is additionally clamped to the account's
    # `expires_at`. Capped at 8 hours: an account disabled at the identity provider keeps
    # its console sessions until an operator ends them there (which the provider reports
    # through the back-channel logout) or until this lifetime runs out.
    auth_session_ttl_seconds: int = Field(default=8 * 3600, ge=60, le=8 * 3600)

    # Sign-in protection. The only password this console checks is the built-in
    # administrator's (everyone else signs in at the identity provider, which runs its own
    # brute-force protection). A sliding window of FAILED sign-ins per source IP is checked
    # BEFORE the password: once a source has `auth_login_ip_limit` failures inside the
    # window, every attempt from it is 429 until the window slides — the correct password
    # included, so guessing is capped at limit/window whatever is guessed. Behind the
    # console NLB (client-IP preservation OFF) every caller presents as the NLB's private
    # IP, so there the window is one bucket for the internet: anyone can keep it tripped
    # and the administrator out of THAT entrance. The host's direct address (AllowedCidr
    # only, where nginx passes the real client address) is the administrator's own bucket
    # and the way in then. There is still no per-name lock (it could not be told apart
    # from this window: there is one name). `0` disables the window. In-process state
    # (`services/login_guard.py`): one uvicorn worker, a restart clears it. Only the
    # transport peer is used — `X-Forwarded-For` is never trusted (see
    # `routers.auth._peer_is_loopback`).
    auth_login_ip_limit: int = Field(default=20, ge=0, le=100_000)
    auth_login_ip_window_seconds: int = Field(default=300, ge=1, le=86400)
    # `/v1`: invalid / missing access credentials — and unknown pairing device codes —
    # per source IP (429 `auth.rate_limited`); valid ones are never counted. `0` disables it.
    auth_api_credential_ip_limit: int = Field(default=20, ge=0, le=100_000)
    auth_api_credential_ip_window_seconds: int = Field(default=300, ge=1, le=86400)

    # A person's access credential for `/v1` (`services/api_access.py`, contract
    # `docs/cn/interfaces/api-access.md`). Longer than the console session ON PURPOSE and
    # separate from it: `auth_session_ttl_seconds` is not affected by any of these.
    #   ttl: the credential's absolute lifetime. The ceiling is what the identity
    #   provider's client registration allows the refresh token behind it (seven days
    #   after the console sign-in it was confirmed from could have ended: the initializer's
    #   `LAUNCHPAD_SESSION_MAX_S`); a longer credential would outlive its own sign-in.
    api_access_ttl_seconds: int = Field(default=7 * 86400, ge=60, le=7 * 86400)
    #   idle: without a `/v1` call for this long the credential ends.
    api_access_idle_seconds: int = Field(default=3 * 86400, ge=60, le=7 * 86400)
    #   keep-alive: the refresh token behind an unused credential is traded this often, so
    #   that the provider's own idle rule (eight hours for the console's client) does not
    #   end what the idle rule above still allows. Well below those eight hours.
    api_access_keepalive_seconds: int = Field(default=2 * 3600, ge=60, le=6 * 3600)
    #   credentials one account may hold at a time
    api_access_max_per_user: int = Field(default=10, ge=1, le=100)
    #   valid `/v1` calls per person per minute (429 `api.rate_limited`); `0` disables it
    api_access_user_rate_per_minute: int = Field(default=60, ge=0, le=100_000)
    #   pairing: how long a program's request waits for a person, how often the program may
    #   ask, and how many requests one source may open per window (`0` disables the window)
    api_access_pairing_ttl_seconds: int = Field(default=600, ge=30, le=900)
    api_access_pairing_interval_seconds: int = Field(default=3, ge=1, le=60)

    # Session-cookie signing secret. Operators may pin it with
    # `LAUNCHPAD_SESSION_SECRET` (any string, 64 hex chars recommended); otherwise a
    # random 32-byte secret is generated on first start and persisted 0600 at
    # `session_secret_file` (under the gitignored `data/`). Rotating either value
    # signs every session out once. The admin password is NOT part of the key.
    session_secret: SecretStr | None = None
    session_secret_file: str = str(DATA_DIR / "session_secret")

    # An unauthenticated console refuses non-loopback callers. This is the
    # explicit "I accept an open console on a reachable interface" override; the
    # hermetic test suite sets it because it runs without a password on purpose.
    allow_open_console: bool = False

    # --- Unified sign-in (OpenID Connect) ------------------------------------------
    # Everyone except the built-in administrator signs in at the shared identity
    # provider (Keycloak): Authorization Code + PKCE from the browser, exchanged by
    # this backend with the client secret, after which the console issues its OWN
    # session cookie. The provider only answers "who is this"; role, validity, status
    # and workspace grants stay in the `users` table (`services/oidc.py`,
    # `services/users.py`). While `oidc_issuer` is empty there is no provider to send
    # anyone to and only the built-in administrator can sign in (local development,
    # the hermetic tests). The redirect URI registered at the provider is
    # `{public_base_url}/api/auth/oidc/callback`.
    #
    # The exact `iss` of the provider's tokens, e.g. `https://<ip>:8443/idp/realms/platform`.
    oidc_issuer: str = ""
    # Which adapter answers for what providers do differently (`services/identity_provider.py`,
    # docs/cn/interfaces/users-and-ownership.md §9). `keycloak`: the provider this
    # product deploys, with everything below. `generic`: any other standard OpenID Connect
    # provider — sign-in, approval and sign-out only; the data pages, the user token on an
    # Agent's call to COA and the directory check are then absent, and the log says so.
    oidc_provider: Literal["keycloak", "generic"] = "keycloak"
    oidc_client_id: str = "launchpad-web"
    # The confidential client's secret; it never leaves this backend.
    oidc_client_secret: SecretStr | None = None
    # PEM bundle with the CA that signed the provider's certificate (the CA the two
    # products share). Trusted for this backend's calls to the provider only
    # (discovery, token, JWKS); empty = the system trust store.
    oidc_ca_bundle: str = ""
    # The identity stack's read-only function (its name, e.g. `<prefix>-<env>-idp-directory`).
    # The console asks it whether a person may still sign in (`get-user`), on every logout
    # notification and every `oidc_directory_check_seconds`: someone disabled at the
    # provider loses the console account and its `/v1` access credentials within that interval
    # at the latest (`services/idp_directory.py`). Empty = never asked; disabling a person
    # is then two manual steps.
    oidc_directory_function: str = ""
    oidc_directory_check_seconds: int = Field(default=900, ge=60, le=86400)
    # Console administrators by the identity provider's group (`services/provider_roles.py`):
    # somebody whose ID token lists `oidc_admin_group` in the claim `oidc_groups_claim` is an
    # administrator of the console from their sign-in on, without approval; taken out of the
    # group, they are a member again. Empty group = the adapter's own: `launchpad-admins` for
    # the bundled provider, none for any other (then administrators are only made by hand in
    # Users, starting from the built-in administrator). Empty claim = the adapter's own:
    # `group_paths` for the bundled provider (full paths, so that only the top-level group
    # counts), `groups` for any other.
    oidc_admin_group: str = ""
    oidc_groups_claim: str = ""
    # The identity stack's applications function (its name, e.g.
    # `<prefix>-<env>-idp-applications`): it lists, approves and rejects the applications
    # for an account people make on the provider's own registration page, and can do
    # nothing to an account that may already sign in (`services/idp_applications.py`).
    # Empty = the function that stands next to the read-only one: `oidc_directory_function`
    # with `-idp-directory` replaced by `-idp-applications` (the host's role is allowed to
    # invoke exactly that one, and a running host learns no new name). With neither, nobody
    # applies through this console: the sign-in page offers no "apply for an account" and
    # Users lists no applications. Closing the form for a while is done at the provider
    # (its `set-applications` action); the sign-in page follows what the provider says.
    oidc_applications_function: str = ""

    # The Gateway target that fronts COA's dedicated MCP service (the wiring tool's
    # `LPCOA_TARGET_NAME`; its tools are `<target>___<tool>`). On a call to one of those
    # tools — and on no other call — an Agent's turn carries the signed-in user's
    # short-lived access token and the caller reference of
    # docs/cn/interfaces/coa-delegation.md (`services/coa_delegation.py`).
    # Empty = this environment has no COA target: nothing is fetched and nothing is carried.
    coa_gateway_target: str = "coa"
    # The data pages (COA's pages inside the console; docs/cn/interfaces/deploy.md §11.0).
    # The browser holds no COA token: nginx asks `GET /api/coa/authorize` before it forwards
    # a data request, and the back end answers with a short-lived access token of the
    # session's user. That token carries the audience the identity provider adds for THIS
    # optional client scope of `launchpad-web`. A sign-in asks for the scope only while the
    # provider's metadata lists it (a provider that does not know a requested scope refuses
    # the sign-in, for everybody), so the default is safe on a console without data pages
    # and on one updated before its provider. Empty = never ask, and the authorize route
    # answers 404.
    coa_console_scope: str = "coa-console"
    # Where the host writes what nginx's data-pages site needs (infra/ec2/data-pages.sh;
    # `LAUNCHPAD_DATA_PAGES_DIR` there too): its `data-pages.env` names COA's entry, to
    # which a grant by login name is sent as the caller (`services/login_grants.py`) — the
    # same entry nginx forwards the pages to. No such file = no data service to grant in.
    data_pages_dir: str = "/etc/nginx/launchpad-data-pages"

    @field_validator("coa_console_scope")
    @classmethod
    def _coa_console_scope_is_one_scope_name(cls, value: str) -> str:
        if value and not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
            raise ValueError("coa_console_scope must be one client-scope name, e.g. coa-console")
        return value

    @field_validator("coa_gateway_target")
    @classmethod
    def _coa_gateway_target_is_a_target_name(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}", value):
            raise ValueError("coa_gateway_target must be a Gateway target name "
                             "([A-Za-z0-9][A-Za-z0-9-]{0,99}) or empty")
        return value

    # How long a freshly approved account stays valid when the approval names no other
    # length: the window starts when an administrator approves the account's first sign-in
    # (`PATCH /api/users/{id}`; the approval dialog shows this number and lets the
    # administrator change it — `extend_days` in the same PATCH).
    auth_account_valid_days: int = Field(default=90, gt=0, le=3650)

    @field_validator("oidc_issuer")
    @classmethod
    def _issuer_is_an_https_url(cls, value: str) -> str:
        issuer = value.strip()
        if issuer and (not issuer.startswith("https://") or issuer.endswith("/")):
            # the authorization code and the tokens travel to this address; and `iss` is
            # compared character for character, so a trailing slash never matches
            raise ValueError("oidc_issuer must be an https:// URL without a trailing slash")
        return issuer

    @model_validator(mode="after")
    def _oidc_is_fully_configured(self) -> "Settings":
        if not self.oidc_issuer:
            return self
        missing = []
        if not self.oidc_client_id.strip():
            missing.append("oidc_client_id")
        if self.oidc_client_secret is None or not self.oidc_client_secret.get_secret_value():
            missing.append("oidc_client_secret")
        if self.auth_password is None or not self.auth_password.get_secret_value():
            # no password = an open console with no sessions at all; and the built-in
            # administrator is the way in while the provider is down
            missing.append("auth_password")
        if missing:
            raise ValueError(f"oidc_issuer is set but {', '.join(missing)} is not")
        if not self.public_base_url.startswith("https://"):
            raise ValueError(
                "oidc_issuer is set but public_base_url is not an https:// address; the "
                "redirect URI registered at the provider is derived from it"
            )
        if self.oidc_ca_bundle and not Path(self.oidc_ca_bundle).is_file():
            raise ValueError(f"oidc_ca_bundle: no such file {self.oidc_ca_bundle!r}")
        return self

    # Populated by bootstrap; empty until then.
    account_id: str = ""
    resources: dict[str, Any] = {}

    # Each agent gets its own least-privilege execution role derived from its spec
    # (app/services/agent_iam.py) instead of every agent assuming one shared role.
    # The escape hatch exists because an over-tight policy fails at *invoke* time,
    # not deploy time: an operator hitting that needs a way back without a code
    # change. Turning it off reverts to the shared role.
    per_agent_execution_roles: bool = True
    # Warn on the Overview surface once this many Launchpad-managed roles exist.
    # The IAM default quota is 1000 roles per account, consumed one per agent.
    agent_role_count_warn_threshold: int = Field(default=800, gt=0)
    # Installed system presets in EVERY workspace are
    # re-published automatically when they fall behind — the installed snapshot pins an
    # older model catalog than the ledger's, or this build ships a newer release; the
    # repair decision is `system_agents.service._repair`'s own. The sweep
    # (`system_agents/auto_repair.py`) runs once
    # `start_delay_s` after startup and `debounce_s` after the last catalog-shaping registry
    # write (a burst of provider edits coalesces into one sweep); its deploy jobs run one at
    # a time per host. `false` turns both triggers off (the per-card 修复快照 stays).
    system_presets_auto_repair: bool = True
    system_presets_auto_repair_start_delay_s: int = Field(default=60, ge=0, le=3600)
    system_presets_auto_repair_debounce_s: int = Field(default=180, ge=0, le=3600)
    # CloudWatch Logs retention for the per-runtime log group
    # (`/aws/bedrock-agentcore/runtimes/<runtime_id>-DEFAULT`), applied by the deploy stage
    # (create-if-missing + PutRetentionPolicy, idempotent, fail-soft). Without it the
    # service-created group keeps every log line forever. Must be one of the values the API
    # accepts; 0 disables the step. The stacks' Lambda log groups carry the same 90 days
    # from CDK (infra/stacks/base_stack.py `LAMBDA_LOG_RETENTION`).
    log_group_retention_days: int = Field(default=90, ge=0)

    @field_validator("log_group_retention_days")
    @classmethod
    def _check_log_group_retention_days(cls, value: int) -> int:
        if value not in LOG_RETENTION_DAYS_ALLOWED:
            raise ValueError(
                "log_group_retention_days must be 0 (disabled) or one of the values "
                f"CloudWatch Logs accepts: {sorted(LOG_RETENTION_DAYS_ALLOWED - {0})}"
            )
        return value

    # An A2A runtime's trailing OTel flush can re-create its just-deleted log group about
    # a second after the teardown, empty. The log-group step therefore runs
    # LAST, waits for the Runtime to be gone (GetAgentRuntime → ResourceNotFound, up to
    # this long), deletes, then settles in the background (re-creations have been seen
    # at +2 s and +18 s): the prefix is re-listed at
    # each offset below (seconds after the first delete), anything re-created is deleted
    # again, two consecutive empty checks end it early. 0 disables the wait; an empty
    # list disables the settle (tests).
    teardown_runtime_gone_timeout_s: int = Field(default=120, ge=0, le=900)
    teardown_log_group_settle_s: list[float] = Field(default=[10.0, 30.0, 60.0], max_length=8)

    @field_validator("teardown_log_group_settle_s")
    @classmethod
    def _settle_schedule_ascending(cls, value: list[float]) -> list[float]:
        if any(v <= 0 or v > 300 for v in value):
            raise ValueError("teardown_log_group_settle_s offsets must be in (0, 300] seconds")
        if value != sorted(value) or len(set(value)) != len(value):
            raise ValueError("teardown_log_group_settle_s offsets must be strictly ascending")
        return value

    # retention of the local `data/builds/<agent>` package scratch (one directory
    # per agent name, recreated on every build; `deployer/build_dirs.py`). On agent delete the
    # agent's directory goes with the other residue; at startup (before interrupted jobs are
    # resumed) the sweep removes the directories of agents without a live ledger row, keeps each
    # live agent's newest `builds_keep_per_agent` directories (today one exists per agent, so
    # any value >= 1 keeps it; 0 purges live agents' scratch too) and trims the oldest first
    # until the root is under `builds_max_gb` GiB (0 = no cap). Keys of config/launchpad.yaml
    # (deploy.md §8.10).
    builds_keep_per_agent: int = Field(default=2, ge=0, le=50)
    builds_max_gb: float = Field(default=10.0, ge=0, le=10_000)

    # Container image supply chain. The gate runs after the push, before the
    # image can back a runtime. The threshold and the off switch are configurable
    # on purpose: an un-overridable gate strands every agent the first time a base
    # image picks up a CVE, and an operator needs a way to ship anyway knowingly.
    image_scan_enabled: bool = True
    image_scan_block_severities: list[str] = ["CRITICAL"]
    image_scan_timeout_s: int = Field(default=300, gt=0)

    # --- CN build-chain mirrors ---
    # China network mirrors for the build chain. These are defaults; an operator
    # overrides them.
    pip_index_url: str = "https://pypi.tuna.tsinghua.edu.cn/simple"
    # optional secondary index for mirror outages (an expired certificate on the
    # primary, for example). Forwarded as PIP_EXTRA_INDEX_URL + UV_INDEX to
    # the zip resolve and CodeBuild. It must be uv-complete:
    # https://mirror.nju.edu.cn/pypi/web/simple is; mirrors.aliyun.com advertises PEP 658
    # .metadata files it does not serve (404) and makes `uv pip` hard-fail. Empty = none.
    pip_extra_index_url: str = ""
    # the BUILD mirror is a separate knob from the HOST mirror above. tuna answers
    # CodeBuild's NAT egress in cn-northwest-1 with an immediate 4xx while the EC2 hosts
    # get 200 from the same URL, and an image build then exits right after "Looking in
    # indexes" with no retry or TLS output (BYOC container builds are hit). Both CodeBuild
    # projects (hub via infra/stacks/base_stack.py, spokes via
    # services/workspace_bootstrap.py) resolve from these two:
    # NJU is uv-complete; Tencent is
    # pip/uv-clean and is the fallback the Dockerfile retries on. Hosts keep tuna.
    codebuild_pip_index_url: str = "https://mirror.nju.edu.cn/pypi/web/simple"
    codebuild_pip_fallback_index_url: str = "https://mirrors.cloud.tencent.com/pypi/simple"
    npm_registry: str = "https://registry.npmmirror.com"
    # Off by default: a bad BASE_IMAGE hard-fails every container build,
    # where a slow/unreachable pip or npm mirror only degrades. Flip on only
    # after `scripts/mirror_base_images.sh` has actually populated the ECR
    # prefix below in this account/region.
    base_image_mirror_enabled: bool = False
    base_image_mirror_prefix: str = "base"
    # --- end CN build-chain mirrors ---

    # The manylinux level the zip deploy paths resolve/install Python wheels for
    # (consumed via app/core/runtime_target.py — see its module docstring for the
    # measured evidence: AgentCore Runtime = AL2023, glibc 2.34, aarch64).
    # manylinux_2_28 matches what current wheel builders publish;
    # "manylinux2014" is the documented safe fallback (the official docs'
    # conservative recommendation) if a runtime image ever reports older glibc.
    runtime_python_platform: str = Field(
        default="manylinux_2_28", pattern=r"^manylinux(2014|_2_\d+)$"
    )

    # AgentCore synchronous runtime requests may run for up to 15 minutes.
    # Keep the SDK read timeout above that service limit so buffered agents can
    # return their final response.
    agentcore_read_timeout_s: int = Field(default=1000, gt=0)

    # how many times a generated runtime (harness / zip_runtime)
    # continues a turn whose completion stopped on `max_tokens` before it gives up with a
    # visible notice. The templates default to 1 themselves; a different value is
    # injected as LAUNCHPAD_MAX_TOKENS_CONTINUATIONS unless the spec's own `env` pins it;
    # 0 = never continue (notice only).
    max_tokens_continuations: int = Field(default=1, ge=0, le=5)
    # The output cap a max_tokens *continuation*
    # call uses instead of the model's MODEL_MAX_TOKENS — a cut-off turn is finished
    # "concisely", so a lower cap bounds the second half. 0 (default) = off: the
    # continuation runs with the model's own cap and the templates stay byte for byte;
    # a non-zero value is injected as LAUNCHPAD_CONTINUATION_MAX_TOKENS unless the spec's
    # own `env` pins it. Restored to the previous cap after the continuation (Harness
    # agents are cached per session).
    continuation_max_tokens: int = Field(default=0, ge=0, le=65536)

    # --- CN evaluation / optimization ---
    # How many canary replay prompts are sent at once (optimization.traffic). Each
    # prompt is an independent
    # session, so this only trades wall clock against how hard the target runtime is
    # pushed; the effective value is clamped to TRAFFIC_MAX_CONCURRENCY, never raised
    # by it — a too-large value must clamp rather than refuse to boot the app.
    traffic_concurrency: int = Field(default=10, ge=1)
    # How many evaluation runs execute concurrently (the cap of app/evaluation/queue.py).
    # Each run is one async job on the evaluation
    # worker (parallel jobs = parallel Runtime sessions);
    # 20 keeps the hub's polling and the
    # judge fan-out bounded (evaluation-engine.md §"settings"). Defined ONCE: pydantic
    # keeps the last definition of a field declared twice, so a second copy with a lower
    # ceiling would silently become the effective cap
    # (tests/test_settings_eval.py fails on a field declared twice).
    eval_max_concurrent_runs: int = Field(default=3, ge=1, le=20)
    # How long one evaluation run waits for its job (evaluator, insights and
    # online-report runs alike). A run that still outlives this can be re-checked
    # (POST /api/eval/runs/{id}/recheck). Ceiling = the worker's 8 h async budget.
    eval_batch_wait_s: int = Field(default=7200, ge=60, le=28800)
    # scored records EACH arm must carry before an experiment / canary verdict
    # may be directional (treatment-wins / control-wins / tie); below it the verdict is
    # `insufficient-n` (operator-overridable, never terminal) even when a p-value says
    # "significant". A record is one evaluator score of one session, so this is ≈ sessions
    # per arm. 10 matches the 9-prompt replay dataset across the three ramp stages: a
    # 90/10 round leaves the treatment at ~1, 50/50 adds ~4–5 each and 1/99 adds ~9 to the
    # treatment, so both arms clear the bar by the final stage without padding the dataset.
    verdict_min_arm_n: int = Field(default=10, ge=1, le=1000)
    # how long canary `cleanup` waits (on its background job thread) for the
    # named endpoints it deleted to stop being listed — DeleteAgentRuntimeEndpoint is
    # eventually consistent (DELETING → gone, 1–2 min). Still-listed names at the
    # deadline are recorded as `artifacts.endpoints_pending`; the row flips to `cleaned`
    # either way. 0 = one listing, no wait.
    canary_cleanup_endpoints_gone_timeout_s: int = Field(default=180, ge=0, le=900)
    # Where evaluation / optimization jobs execute. "runtime"
    # = the system-managed `launchpad_eval_worker` AgentCore Runtime, invoked
    # asynchronously — the only production executor. "inprocess" runs the same engine
    # library on this host and is allowed only for the hermetic suite, `make dev`
    # without a deployed worker, and the synchronous SCORE NOW call; in run_mode=prod
    # the batch/online/insights/recommend/optimize submit paths refuse it with 409
    # `evaluation.executor_not_allowed` (evaluation/executor.py::select_executor).
    eval_executor: Literal["runtime", "inprocess"] = "runtime"
    # Judge / actor-simulator models (strands_evals evaluators, ActorSimulator): catalog ids
    # only, built solely by aws_clients.build_chat_model; max_tokens >= MIN_MODEL_MAX_TOKENS.
    # Every model role below starts EMPTY: nothing is built in, so a role has a model only
    # once an administrator registered one and chose it (Settings → Model Providers → Model
    # roles), or env / launchpad.yaml names one. A value is checked against the catalog where
    # it is used (`services/model_roles.resolve`), not here — the catalog is ledger data and
    # is not loaded yet when Settings is built.
    eval_judge_model_id: str = ""
    # The model roles an administrator may override on
    # Settings → Model Providers → Model roles (`services/model_roles.py`; ledger
    # `platform_settings`, re-applied to every rebuilt Settings by the hook below).
    # Precedence: console override > env > launchpad.yaml > default. Read them per call
    # through `get_settings()`, never at import. `agent_default_model_id` is the model of
    # a spec submitted without one (`schemas.agent.agent_default_model_id()`) and the V2
    # wizard's pre-selection (`GET /api/model-defaults`); `eval_judge_fallback_model_id`
    # is reserved ("" = none) — no consumer falls back to it in this build.
    agent_default_model_id: str = ""
    eval_judge_fallback_model_id: str = ""
    # the judge of the insights FailureAnalysis detector (`strands_eval.insights`)
    # — a separate role because a reasoning judge can spend any budget before answering it;
    # every other judge call stays on `eval_judge_model_id`
    eval_failure_detection_model_id: str = ""
    # The model the memory
    # extraction pipeline (hub → `memory_extract` SQS message → Lambda) summarises with — a
    # chat model, no tools; its input limit bounds one extraction. The hub
    # names it in every message ; the `memory_extract` role on the Model roles tab.
    memory_extract_model_id: str = ""
    # The operator host allowlist
    # is not a precondition for registering an OpenAI-compatible provider. EMPTY (the
    # default) = any public https host passes the write-time check and the per-request SSRF
    # guard (`model_probe.guard_base_url`: https only, a hostname, DNS resolved before every
    # request with loopback / private / link-local / IMDS refused). NON-EMPTY = "lock mode":
    # only the listed hosts (exact or `*.suffix`) are accepted — 422
    # `model_provider.host_not_allowed`. Operator-set (yaml / env), never widened from the
    # console.
    model_provider_allowed_hosts: list[str] = []
    # hosts that are refused ALWAYS (exact or `*.suffix`), whatever the allowlist
    # says — the operator's denylist for an endpoint the region boundary must never reach.
    model_provider_denied_hosts: list[str] = []
    # The model gateway belongs to no environment, so its key need not be copied into a
    # `launchpad-<provider>-<env>-api-key` parameter of each one: the deployment may name
    # ONE SecureString the operator already has (the host template's `ModelKeyParameter`,
    # which gives the host role the read of exactly that parameter). An administrator may
    # then point a shared provider at it. The console reads it and never writes, tags or
    # deletes it, and the teardown leaves it (`core/model_credential_names.py`). Empty (the
    # default): every key parameter is this environment's own.
    model_key_parameter: str = Field(default="", pattern=r"^[A-Za-z0-9_.-]{0,128}$")
    eval_judge_max_tokens: int = Field(default=1024, ge=_CN_MIN_MODEL_MAX_TOKENS, le=65536)
    # eval_judge_max_tokens is the FLOOR a judge / optimizer / summariser call
    # starts from (the catalog raises it per model — `default_judge_max_tokens` of the row,
    # see schemas.agent.model_capabilities()); a call that hits the
    # model's output limit is retried with the budget doubled, at most twice, never above
    # this cap (evaluation/judge_budget.py, services/strands_eval/model_calls.py).
    eval_judge_max_tokens_cap: int = Field(default=16384, ge=_CN_MIN_MODEL_MAX_TOKENS,
                                           le=65536)
    # judge calls per job are I/O-bound: sessions scored in parallel on the worker
    eval_judge_concurrency: int = Field(default=4, ge=1, le=32)
    # The worker's scenario replay and its judge
    # calls retry a transient upstream error (a provider 5xx, throttling, a read
    # timeout — `runtime_invoke.is_upstream_transient`)
    # up to 3 attempts, waiting these many seconds before the 2nd / 3rd attempt (the last
    # value repeats). Comma-separated; "0" retries at once. Rendered into the worker on
    # install / repair; the in-process executor and SCORE NOW read it live. Tests set "0".
    eval_transient_retry_backoff_seconds: str = "5,15"

    @field_validator("eval_transient_retry_backoff_seconds")
    @classmethod
    def _transient_backoff_parses(cls, value: str) -> str:
        parse_backoff_seconds(value)  # raises on a non-numeric / negative / empty entry
        return value

    @property
    def eval_transient_retry_backoff(self) -> tuple[float, ...]:
        """``eval_transient_retry_backoff_seconds`` as the wait tuple the worker takes."""
        return parse_backoff_seconds(self.eval_transient_retry_backoff_seconds)
    eval_actor_model_id: str = ""
    # Job sharding / health: a run whose estimated judge time exceeds the
    # budget, or whose session count exceeds the cap, is split into shard jobs; a job
    # whose status.json is older than eval_job_stale_s is re-dispatched (attempt+1).
    eval_job_budget_s: int = Field(default=25200, ge=60, le=28800)
    eval_job_max_sessions: int = Field(default=150, ge=1, le=1000)
    eval_job_stale_s: int = Field(default=600, ge=30, le=7200)
    # from-sessions jobs running at once per backend process; each one
    # fans out FROM_SESSIONS_WORKERS Logs Insights reads, so N filed jobs would otherwise
    # be N × 4 concurrent CloudWatch queries. A job past the cap stays `queued` on a slot.
    from_sessions_job_concurrency: int = Field(default=2, ge=1, le=8)
    # Optional CloudWatch mirror of every result record (EMF) under this log-group
    # prefix so the Global "results log group" link resolves; "" = SQLite only.
    eval_results_log_group_prefix: str = ""
    # a run that judged fewer than this share of its expected units (turns, sessions,
    # tool calls) is flagged — the console warns and the coverage EMF line marks it
    eval_coverage_min: float = Field(default=0.9, ge=0.0, le=1.0)
    # the wall-clock bound of ONE judge call (the client's read timeout × its retries ×
    # the engine's transient retries have no overall cap of their own); past it the unit is a
    # `judge_deadline` error row. Carried to the worker on the job spec.
    eval_judge_deadline_s: int = Field(default=300, ge=10, le=3600)
    # an optional judge-token budget per run (0 = none), split over the run's shards; a
    # job that spent its share starts no further session and completes with what it judged
    eval_run_token_budget: int = Field(default=0, ge=0)
    # Lambda code evaluators (the Global CustomCode kind) — off until a workspace
    # opts in; the worker role then gains lambda:InvokeFunction on launchpad-evalfn-* (the
    # flag rides in the worker preset spec env, so switching it on redeploys the worker).
    eval_code_evaluators_enabled: bool = False
    # Online evaluation scheduler: a hub daemon thread scanning idle
    # sessions every tick and dispatching one online_eval job per config per tick.
    online_eval_enabled: bool = True
    online_eval_tick_s: int = Field(default=60, ge=10, le=3600)
    online_eval_batch: int = Field(default=20, ge=1, le=200)
    # a sample whose evaluation failed for a transient reason (throttling, timeout,
    # infrastructure / telemetry readiness, a failed or lost job) is dispatched again after
    # each wait — one retry per entry ([] = never retry); an agent failure never is
    online_eval_retry_backoff_s: list[int] = Field(default_factory=lambda: [300, 900],
                                                   max_length=5)
    # Recommendation providers for a run's recommendations (app/optimization/providers):
    # the console offers the catalog's enabled chat models, this role's model first.
    prompt_opt_default_model_id: str = ""
    # strands-harness-optimizer provider: disabled by default — its
    # reflection agent carries a `shell` tool; gepa_lite stays the default provider.
    prompt_opt_harness_optimizer_enabled: bool = False
    prompt_opt_epochs: int = Field(default=2, ge=1, le=10)
    # Sessions a provider reads from the pinned run (worst-first + a best-scoring
    # contrast set) and the reflection call's output budget.
    prompt_opt_max_sessions: int = Field(default=30, ge=3, le=100)
    prompt_opt_max_tokens: int = Field(default=8192, ge=512, le=16000)
    # Read timeout of the (streaming) reflection call — bounds the gap between chunks.
    prompt_opt_read_timeout_s: int = Field(default=900, gt=0)
    # --- end CN evaluation / optimization ---

    # Logs Insights SOURCE for every observability query builder (observability.py
    # q_* functions). "both" (default) reads the shared aws/spans destination AND
    # every per-runtime log group — belt-and-suspenders, because Transaction Search may not
    # be ACTIVE in the account/region (its destination is CloudWatchLogs only once the
    # bootstrap has flipped it). Narrow to "spans" or "runtime_logs" if one source turns out
    # empty or unavailable in this account/region.
    observability_spans_source: Literal["spans", "runtime_logs", "both"] = "both"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _YamlSource(settings_cls),
            file_secret_settings,
        )


# Callables run on every freshly built ``Settings`` before ``get_settings`` caches it. The
# console model-role overrides register one (`app.services.model_roles`), so an override
# survives every ``get_settings.cache_clear()`` (default-workspace resource writes and the
# tests clear the cache at runtime). A registry rather than an import keeps this module free
# of app imports (upstream #275 mechanism).
_SETTINGS_HOOKS: list[Callable[["Settings"], None]] = []


def register_settings_hook(hook: Callable[["Settings"], None]) -> None:
    """Run ``hook`` on every Settings ``get_settings`` builds (idempotent)."""
    if hook not in _SETTINGS_HOOKS:
        _SETTINGS_HOOKS.append(hook)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    for hook in _SETTINGS_HOOKS:
        hook(settings)
    return settings
