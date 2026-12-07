"""The environment a tool the backend starts gets: `uv`, `pip` and `git`.

A resolver reads requirement lines a member wrote (`AgentSpec.requirements`, the
`requirements.txt` of an uploaded zip), and both tools expand `${NAME}` in a
requirements file from their own environment. The backend's environment holds the
built-in administrator's password, the session signing key and the identity
provider's client secret (`/etc/launchpad/env`), so a build tool is never handed it:
`build_env()` is the ONE environment every `uv` / `pip` subprocess of the backend gets
(`tests/test_requirements_injection.py` fails on a call that passes anything else).

What it carries is what a resolve or an install needs and nothing that is the
backend's own: where the tools and their caches are, the locale, how the package
index is reached (CA bundle, proxy) and which index it is — the last from `Settings`,
never from the ambient `UV_*` / `PIP_*` variables.

`git` clones a repository a member named (`services/skill_ingest`): it starts from the
same allowlist (`ambient_env()`) and adds its own settings there.
"""

import os

from app.core.config import get_settings

# Ambient variables a tool needs. Everything else stays behind — in particular
# every `LAUNCHPAD_*` and `AWS_*` variable, and any `UV_*` / `PIP_*` option the process
# happened to inherit (an inherited `PIP_CONFIG_FILE` or `UV_EXTRA_INDEX_URL` would widen
# the index boundary `services/requirements_txt` draws).
PASSED_THROUGH = (
    "PATH", "HOME", "VIRTUAL_ENV", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE",
    "UV_CACHE_DIR", "PIP_CACHE_DIR", "XDG_CACHE_HOME",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
)


def ambient_env() -> dict[str, str]:
    """The allowlisted variables of the process, and nothing else of its environment."""
    return {name: os.environ[name] for name in PASSED_THROUGH if name in os.environ}


def build_env() -> dict[str, str]:
    """The allowlisted ambient variables plus the configured package index.

    uv deprecates `UV_INDEX_URL` in favor of `UV_DEFAULT_INDEX` — both are set to the
    same value so the mirror applies whichever uv release runs the resolve.
    """
    settings = get_settings()
    env = ambient_env()
    env["UV_INDEX_URL"] = settings.pip_index_url
    env["UV_DEFAULT_INDEX"] = settings.pip_index_url
    env["PIP_INDEX_URL"] = settings.pip_index_url
    if settings.pip_extra_index_url:
        # the optional secondary index — uv's additional indexes (UV_INDEX)
        # and pip's extra index — consulted after the primary mirror.
        env["UV_INDEX"] = settings.pip_extra_index_url
        env["PIP_EXTRA_INDEX_URL"] = settings.pip_extra_index_url
    return env
