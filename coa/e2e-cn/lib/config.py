"""Run parameters. They come from the environment (E2E_*); the runner (run.py) puts what it
was given on its command line and what the fixtures file says there first. Credentials are
never read from, or written to, a file by this package."""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample-data"
# The one realm of the self-hosted identity provider (idp/init/idp_init.py REALM). Fixed, not a setting.
IDP_REALM = "platform"


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def evidence_base() -> Path:
    """The directory the runs' evidence goes to: E2E_EVIDENCE_DIR, which has no default.

    Evidence holds screenshots and answers of a deployment. It is kept out of every git
    checkout: a file there can end up in an image's build context or in a commit.
    """
    given = _env("E2E_EVIDENCE_DIR")
    if not given:
        _refuse(
            "no evidence directory was given and there is no default: "
            "pass --evidence-dir (or set E2E_EVIDENCE_DIR) to a directory outside the checkout"
        )
    path = Path(given).expanduser().resolve()
    inside = checkout_holding(path)
    if inside:
        _refuse(
            f"the evidence directory {path} is inside the git checkout {inside}: "
            "keep evidence outside every checkout (it would enter build contexts and commits)"
        )
    return path


def _refuse(reason: str) -> NoReturn:
    print(f"ERROR: e2e-cn: refusing to run: {reason}.", file=sys.stderr)
    raise SystemExit(2)  # the exit status of a refusal in every script of the repository


def checkout_holding(path: Path) -> Path | None:
    """The top of the git checkout `path` is in (a worktree included), else None. `path` need not exist."""
    path = Path(path).expanduser().resolve()
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder
    return None


@dataclass
class Config:
    # The COA entry: the realm, the API and the AgentCore endpoints for clients that are not a browser.
    base_url: str
    login: str  # keycloak: the deployment's own identity provider, behind the entry
    tls: str  # strict | ignore | ca
    ca_file: str | None
    ns_language: str  # en | ja | zh
    run_id: str
    headed: bool
    admin_user: str | None
    # The password the administrator signs in with now, and the one to choose when the
    # identity provider asks for a new one (the first sign-in of the first administrator).
    admin_password: str | None = field(repr=False, default=None)
    admin_new_password: str | None = field(repr=False, default=None)
    viewer_user: str | None = None
    viewer_password: str | None = field(repr=False, default=None)
    viewer_new_password: str | None = field(repr=False, default=None)
    name_prefix: str = "e2e-"
    # The Launchpad console: where the data pages are, and where the browser goes.
    console_url: str | None = None
    # The console's built-in administrator, who approves an account at its first sign-in.
    console_user: str | None = None
    console_password: str | None = field(repr=False, default=None)
    console_workspace: str | None = None
    admin_email: str | None = None  # the first administrator's e-mail, as the console files the account
    # data sources
    glue_catalog_id: str | None = None
    glue_region: str | None = None
    glue_database: str | None = None
    jdbc_engine: str = "PostgreSQL"
    jdbc_host: str | None = None
    jdbc_port: str = "5432"
    jdbc_database: str | None = None
    jdbc_secret_arn: str | None = None
    jdbc_schema_filter: str | None = "e2e_supply"
    jdbc_submit: bool = True
    docs_dir: Path = SAMPLE / "docs-en"
    docs_ascii_names: bool = False
    # zh namespace (item 12)
    zh_glue_database: str | None = None
    zh_docs_dir: Path = SAMPLE / "docs-zh"
    zh_names: str = "zh"  # zh | ascii : which table definitions the zh Glue database uses
    # serve / mcp (derived from <base>/runtime-config.json when unset)
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    mcp_client_id: str | None = None
    mcp_url: str | None = None
    api_url: str | None = None
    # timeouts (seconds)
    t_scan: int = 1800
    t_induction: int = 2400
    t_answer: int = 300
    t_page: int = 30  # a page or an element to appear, where a step names no time of its own
    t_docs: int = 2400

    @property
    def evidence_dir(self) -> Path:
        return evidence_base() / self.run_id

    @property
    def secrets(self) -> list[str]:
        held = (self.admin_password, self.admin_new_password, self.viewer_password, self.viewer_new_password)
        held += (self.console_password,)
        return [s for s in held if s]

    @property
    def idp_realm_url(self) -> str:
        """Where the self-hosted realm is served through the entry; also its issuer. No trailing slash."""
        return f"{self.base_url}/idp/realms/{IDP_REALM}"

    @property
    def browser_url(self) -> str:
        """Where the browser-driven items open pages: the console when one is named."""
        return self.console_url or self.base_url

    def name(self, suffix: str) -> str:
        """Display name of something this run creates, e.g. e2e-<run-id>-glue."""
        return f"{self.name_prefix}{self.run_id}-{suffix}" if suffix else f"{self.name_prefix}{self.run_id}"


def load() -> Config:
    base = _env("E2E_BASE_URL")
    if not base:
        raise SystemExit("E2E_BASE_URL is required (e.g. https://<ENTRY_IP>:8443)")
    base = base.rstrip("/")
    login = (_env("E2E_LOGIN", "keycloak") or "").lower()
    if login != "keycloak":
        raise SystemExit("E2E_LOGIN: the only identity provider is the deployment's own ('keycloak')")
    tls = (_env("E2E_TLS", "strict") or "").lower()
    ca = _env("E2E_CA_FILE")
    if tls not in ("strict", "ignore", "ca"):
        raise SystemExit("E2E_TLS must be strict, ignore or ca")
    if tls == "ca" and not (ca and Path(ca).is_file()):
        raise SystemExit("E2E_TLS=ca needs E2E_CA_FILE pointing at the CA certificate (PEM)")
    run_id = _env("E2E_RUN_ID") or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", run_id):
        raise SystemExit("E2E_RUN_ID: lower-case letters, digits and '-' only, at most 31 characters")
    return Config(
        base_url=base,
        login=login,
        tls=tls,
        ca_file=ca,
        ns_language=_env("E2E_NS_LANGUAGE", "en"),
        run_id=run_id,
        headed=_env("E2E_HEADED", "0") == "1",
        admin_user=_env("E2E_ADMIN_USER"),
        admin_password=_env("E2E_ADMIN_PASSWORD"),
        admin_new_password=_env("E2E_ADMIN_NEW_PASSWORD"),
        viewer_user=_env("E2E_VIEWER_USER"),
        viewer_password=_env("E2E_VIEWER_PASSWORD"),
        viewer_new_password=_env("E2E_VIEWER_NEW_PASSWORD"),
        name_prefix=_env("E2E_NAME_PREFIX", "e2e-"),
        console_url=(_env("E2E_CONSOLE_URL") or "").rstrip("/") or None,
        console_user=_env("E2E_CONSOLE_USER"),
        console_password=_env("E2E_CONSOLE_PASSWORD"),
        console_workspace=_env("E2E_CONSOLE_WORKSPACE"),
        admin_email=_env("E2E_ADMIN_EMAIL"),
        glue_catalog_id=_env("E2E_GLUE_CATALOG_ID"),
        glue_region=_env("E2E_GLUE_REGION"),
        glue_database=_env("E2E_GLUE_DATABASE"),
        jdbc_engine=_env("E2E_JDBC_ENGINE", "PostgreSQL"),
        jdbc_host=_env("E2E_JDBC_HOST"),
        jdbc_port=_env("E2E_JDBC_PORT", "5432"),
        jdbc_database=_env("E2E_JDBC_DATABASE"),
        jdbc_secret_arn=_env("E2E_JDBC_SECRET_ARN"),
        jdbc_schema_filter=_env("E2E_JDBC_SCHEMA_FILTER", "e2e_supply"),
        jdbc_submit=_env("E2E_JDBC_SUBMIT", "1") == "1",
        docs_dir=Path(_env("E2E_DOCS_DIR", str(SAMPLE / "docs-en"))),
        docs_ascii_names=_env("E2E_DOCS_ASCII_NAMES", "0") == "1",
        zh_glue_database=_env("E2E_ZH_GLUE_DATABASE"),
        zh_docs_dir=Path(_env("E2E_ZH_DOCS_DIR", str(SAMPLE / "docs-zh"))),
        zh_names=_env("E2E_ZH_NAMES", "zh"),
        oidc_issuer=_env("E2E_OIDC_ISSUER"),
        oidc_client_id=_env("E2E_OIDC_CLIENT_ID"),
        mcp_client_id=_env("E2E_MCP_CLIENT_ID"),
        mcp_url=_env("E2E_MCP_URL"),
        api_url=_env("E2E_API_URL"),
        t_scan=int(_env("E2E_T_SCAN", "1800")),
        t_induction=int(_env("E2E_T_INDUCTION", "2400")),
        t_answer=int(_env("E2E_T_ANSWER", "300")),
        t_page=int(_env("E2E_T_PAGE", "30")),
        t_docs=int(_env("E2E_T_DOCS", "2400")),
    )
