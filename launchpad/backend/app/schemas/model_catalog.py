"""The model catalog snapshot — pure data, no database import.

The registry (`services/model_registry.py`, tables `model_providers` / `models` /
`model_catalog_changes` / `workspace_model_settings`) publishes an immutable ``Catalog``
into the process-global holder below; `schemas/agent.py` offers function **views** over
`current()` (``providers()``, ``model_catalog_table()``, ``allowed_model_ids()``,
``model_capabilities()``, …), so its consumers read plain dicts and
tuples while the data comes from the ledger.

The registry starts EMPTY: every provider and every model is a row an administrator (or a
member, for a personal provider) registers through `/api/settings/model-providers` — in a real
environment the model gateway. Nothing is seeded and nothing is built in, so before the first
registration the snapshot has no provider, no chat model and no embedding model; the callers
that need one refuse with a message naming the page to register it on.

This module may be imported at `Settings` validation time (the validators import the catalog)
and from the deployer / evaluation background threads: it must stay free of DB and AWS.

"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("launchpad.model_catalog")

# ── constants shared with schemas/agent.py (re-exported there) ───────────────────────
# A reasoning model spends its ceiling on reasoning first: under ~200 tokens the text block
# can come back empty. Generated runtimes never
# request fewer than this.
MIN_MODEL_MAX_TOKENS = 256
# Per-call output ceiling a generated runtime gets when the spec sets none and the model
# is outside the catalog (custom BYOC ids, stale stored specs).
DEFAULT_RUNTIME_MAX_TOKENS = 4096
# OpenAI-compatible chat models: most such endpoints cap `max_tokens` at
# 8k–16k per call (their model cards); the catalog defaults to the conservative 8192 and a
# `max=<n>` trait raises it per model. Judges start from 4096.
DEFAULT_OPENAI_COMPATIBLE_MAX_TOKENS = 8192
DEFAULT_OPENAI_COMPATIBLE_JUDGE_MAX_TOKENS = 4096

PROVIDER_OPENAI_COMPATIBLE = "openai_compatible"
PROVIDER_KINDS: tuple[str, ...] = (PROVIDER_OPENAI_COMPATIBLE,)
MODEL_KIND_CHAT = "chat"
MODEL_KIND_EMBEDDING = "embedding"
MODEL_KINDS: tuple[str, ...] = (MODEL_KIND_CHAT, MODEL_KIND_EMBEDDING)
SOURCE_PROBED = "probed"
SOURCE_MANUAL = "manual"
SOURCE_UNKNOWN = "unknown"  # per-field only: a probe that could not settle the field
ROW_SOURCES: tuple[str, ...] = (SOURCE_PROBED, SOURCE_MANUAL)
FIELD_SOURCES: tuple[str, ...] = (*ROW_SOURCES, SOURCE_UNKNOWN)
# The capability fields a probe may settle; everything else is `manual`.
CAPABILITY_FIELDS: tuple[str, ...] = (
    "tools", "streaming", "vision", "documents", "temperature", "top_p", "default_max_tokens",
    "max_output_tokens", "default_judge_max_tokens", "embedding_dimension",
    "embedding_max_chars",
)
# The fields whose provenance `models.capability_sources` records:
# `embedding_max_chars` is an editable column without a source.
CAPABILITY_SOURCE_FIELDS: tuple[str, ...] = tuple(
    f for f in CAPABILITY_FIELDS if f != "embedding_max_chars")
PROBED_CAPABILITY_FIELDS: tuple[str, ...] = (
    "tools", "streaming", "temperature", "top_p", "embedding_dimension",
)

# What an embedding row gets when its registration names no input limit (characters of one
# text sent to the endpoint).
DEFAULT_EMBEDDING_MAX_CHARS = 8000

# Model-spec grammar (admin tooling and tests): comma-separated `api_model_name[:trait[+trait…]]`;
# traits `tools` (default), `notools`, `vision`, `documents`, `nostream`, `notemp`, `max=<n>`,
# `judge=<n>`.
_MODEL_TRAITS = frozenset({"tools", "notools", "vision", "documents", "nostream", "notemp"})
_MODEL_TRAIT_VALUES = frozenset({"max", "judge"})

# The keys of a catalog row in its dict shape (``schemas.agent.model_catalog_table()``) —
# what the hub builder and the templates index; never extended.
LEGACY_MODEL_KEYS: tuple[str, ...] = (
    "model_id", "provider", "kind", "label", "api_model_name", "base_url",
    "credential_provider", "vision", "temperature", "tools", "streaming",
    "default_max_tokens", "default_judge_max_tokens", "max_output_tokens",
)
LEGACY_PROVIDER_KEYS: tuple[str, ...] = (
    "kind", "label", "base_url", "credential_provider", "ssm_parameter", "api_key_env",
    "id_prefix",
)


def parse_provider_models(spec: str) -> list[tuple[str, dict[str, Any]]]:
    """``api_model_name[:trait+trait…]`` entries → ``[(api_model_name, traits)]``.

    Raises ``ValueError`` on an unknown trait or an empty name so a typo in the override is a
    start-up failure, not a silently missing model."""
    entries: list[tuple[str, dict[str, Any]]] = []
    for raw in str(spec or "").split(","):
        item = raw.strip()
        if not item:
            continue
        name, _, trait_text = item.partition(":")
        name = name.strip()
        if not name or any(ch.isspace() for ch in name):
            raise ValueError(f"model catalog override: bad model name in {item!r}")
        traits: dict[str, Any] = {"tools": True, "vision": False, "documents": False,
                                  "streaming": True, "temperature": True}
        for trait in filter(None, (t.strip() for t in trait_text.split("+"))):
            key, has_value, value = trait.partition("=")
            if has_value and key in _MODEL_TRAIT_VALUES:
                if not value.isdigit() or int(value) < MIN_MODEL_MAX_TOKENS:
                    raise ValueError(
                        f"model catalog override: {key}= needs an integer ≥ "
                        f"{MIN_MODEL_MAX_TOKENS} in {item!r}"
                    )
                traits[key] = int(value)
            elif not has_value and key in _MODEL_TRAITS:
                if key == "notools":
                    traits["tools"] = False
                elif key == "nostream":
                    traits["streaming"] = False
                elif key == "notemp":
                    traits["temperature"] = False
                else:
                    traits[key] = True
            else:
                raise ValueError(
                    f"model catalog override: unknown trait {trait!r} in {item!r} "
                    f"(allowed: {', '.join(sorted(_MODEL_TRAITS | _MODEL_TRAIT_VALUES))})"
                )
        entries.append((name, traits))
    return entries


def openai_compatible_entry(provider: str, api_model_name: str,
                            traits: dict[str, Any] | None,
                            provider_row: Mapping[str, Any]) -> dict[str, Any]:
    """One catalog row (dict shape) for ``api_model_name`` on the provider ``provider``,
    whose row (same dict shape as `ProviderRow.legacy()`) is ``provider_row``."""
    if provider_row["kind"] != PROVIDER_OPENAI_COMPATIBLE:
        raise ValueError(f"provider {provider!r} is not OpenAI-compatible")
    traits = dict(traits or {})
    return {
        "model_id": f"{provider_row['id_prefix']}{api_model_name}",
        "provider": provider,
        "kind": PROVIDER_OPENAI_COMPATIBLE,
        "label": f"{api_model_name.rsplit('/', 1)[-1]} ({provider_row['label']})",
        "api_model_name": api_model_name,
        "base_url": provider_row["base_url"],
        "credential_provider": provider_row["credential_provider"],
        "vision": bool(traits.get("vision", False)),
        "temperature": bool(traits.get("temperature", True)),
        "tools": bool(traits.get("tools", True)),
        "streaming": bool(traits.get("streaming", True)),
        "default_max_tokens": int(traits.get("max", DEFAULT_OPENAI_COMPATIBLE_MAX_TOKENS)),
        "default_judge_max_tokens": int(
            traits.get("judge", DEFAULT_OPENAI_COMPATIBLE_JUDGE_MAX_TOKENS)),
        "max_output_tokens": None,
    }


def build_model_catalog(spec: str, provider_row: Mapping[str, Any]
                        ) -> dict[str, dict[str, Any]]:
    """The rows of ``spec`` (the grammar above) on ``provider_row`` (a provider row in its
    dict shape, carrying its ``name``), in catalog order = picker order. Pure; used by
    tooling and tests — the registry builds its rows from the ledger."""
    catalog: dict[str, dict[str, Any]] = {}
    for api_model_name, traits in parse_provider_models(spec):
        entry = openai_compatible_entry(str(provider_row["name"]), api_model_name, traits,
                                        provider_row)
        catalog[entry["model_id"]] = entry
    return catalog


# ── who is asking ────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Principal:
    """The console account a catalog read or a model pick is made for: the catalog visible
    to it = every WORKSPACE-scope provider's models + the account's OWN personal providers'
    models; administrators see everything. ``WORKSPACE_ONLY`` (no account, not an admin) is
    the shared catalog alone — what a preset snapshot or an internal render uses; ``None``
    (no principal) keeps every row (workers, the deploy-job re-validation)."""

    user_id: str | None
    is_admin: bool = False

    def sees_provider(self, row: ProviderRow) -> bool:
        if self.is_admin or row.scope != "personal":
            return True
        return self.user_id is not None and row.owner_id == self.user_id


WORKSPACE_ONLY = Principal(user_id=None, is_admin=False)


# ── snapshot rows ────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ProviderRow:
    """One model source. ``id`` is the registry row (`mp_…`); a row built outside the
    registry (tooling, tests) has none. No key material anywhere — only names."""

    name: str
    kind: str
    label: str
    base_url: str | None
    credential_provider: str
    ssm_parameter: str | None
    api_key_env: str | None
    enabled: bool
    id_prefix: str
    id: str | None = None
    probe_state: str = "never"
    # owner-bound providers — the creating account (`users.id`, None = the
    # platform's / an administrator's) and the visibility scope (`personal` | `workspace`);
    # not part of the dict row (pickers filter on them through `Catalog.visible_model_ids`)
    owner_id: str | None = None
    scope: str = "workspace"
    # Whether the REGISTRY ROW holds a key the hub registered
    # from its SSM parameter (`key_version` / `key_last4` / `key_entered_at` — reset by
    # `update_provider` in the same commit as a host change, gone with a deleted row). The row
    # is the hub's ONE source for "a key is registered / the hub may read it": see
    # `hub_holds_key`; no workspace `model_credentials` record is consulted on the hub.
    key_registered: bool = False

    def hub_holds_key(self, *, host_env: bool = True) -> bool:
        """THE hub predicate — whether the hub itself holds this provider's
        key. ``host_env=False`` asks only "does the row hold a registered key" — what licenses
        the hub's SSM read (`aws_clients.provider_api_key`) and what a host change must clear;
        ``host_env=True`` (default) adds the row's `credential_env` variable when the hub
        process exports it. Every hub-side "configured" decision reads this; per-WORKSPACE
        availability (another account's Identity vault) stays
        `schemas.agent.provider_configured` with that workspace's resource map."""
        if self.key_registered:
            return True
        if not host_env:
            return False
        return bool(os.environ.get(str(self.api_key_env or ""), "").strip())

    def legacy(self) -> dict[str, Any]:
        """This provider in its dict shape (``schemas.agent.providers()``)."""
        return {
            "kind": self.kind,
            "label": self.label,
            "base_url": self.base_url,
            "credential_provider": self.credential_provider,
            "ssm_parameter": self.ssm_parameter,
            "api_key_env": self.api_key_env,
            "id_prefix": self.id_prefix,
        }


@dataclass(frozen=True)
class ModelRow:
    """One catalog model. ``kind`` is ``chat`` | ``embedding``; ``provider_kind`` the
    serving provider's kind (what the dict row calls ``kind``)."""

    model_id: str
    provider: str
    provider_kind: str
    kind: str
    label: str
    api_model_name: str
    base_url: str | None
    credential_provider: str
    tools: bool
    streaming: bool
    vision: bool
    temperature: bool
    top_p: bool
    default_max_tokens: int
    max_output_tokens: int | None
    default_judge_max_tokens: int | None
    embedding_dimension: int | None
    embedding_max_chars: int | None
    enabled: bool
    default: bool
    source: str
    id: str | None = None
    sort_order: int = 0
    # Takes a PDF as a document content block. Not part of the dict shapes below: only the
    # attachment rule reads it (``schemas.agent.supports_native_documents``).
    documents: bool = False

    def legacy(self) -> dict[str, Any]:
        """This model in its dict shape (``schemas.agent.model_catalog_table()``)."""
        return {
            "model_id": self.model_id,
            "provider": self.provider,
            "kind": self.provider_kind,
            "label": self.label,
            "api_model_name": self.api_model_name,
            "base_url": self.base_url,
            "credential_provider": self.credential_provider,
            "vision": self.vision,
            "temperature": self.temperature,
            "tools": self.tools,
            "streaming": self.streaming,
            "default_max_tokens": self.default_max_tokens,
            "default_judge_max_tokens": self.default_judge_max_tokens,
            "max_output_tokens": self.max_output_tokens,
        }

    def legacy_capabilities(self) -> dict[str, Any]:
        """This model's capability dict (``schemas.agent.model_capabilities()``)."""
        return {
            "vision": self.vision,
            "temperature": self.temperature,
            "tools": self.tools,
            "streaming": self.streaming,
            "default_judge_max_tokens": self.default_judge_max_tokens,
            **({"max_output_tokens": self.max_output_tokens} if self.max_output_tokens else {}),
        }

    def descriptor(self, catalog_version: int) -> dict[str, Any]:
        """The resolved model descriptor a job payload carries to a worker.

        Additive fields: ``provider`` (the registry name the hub resolves a key for)
        and, for an embedding row, ``embedding: {dimension, max_chars}`` (what an index
        mapping and the extractor Lambda need)."""
        out = {
            "model_id": self.model_id,
            "kind": self.provider_kind,
            "model_kind": self.kind,
            "base_url": self.base_url,
            "api_model_name": self.api_model_name,
            "credential_provider": self.credential_provider,
            "streaming": self.streaming,
            "inference_params": {"temperature": self.temperature, "top_p": self.top_p},
            "judge_max_tokens": self.default_judge_max_tokens,
            "default_max_tokens": self.default_max_tokens,
            "max_output_tokens": self.max_output_tokens,
            "catalog_version": catalog_version,
            "provider": self.provider,
        }
        if self.kind == MODEL_KIND_EMBEDDING:
            out["embedding"] = {
                "dimension": self.embedding_dimension,
                "max_chars": self.embedding_max_chars,
            }
        return out


def model_row_from_legacy(entry: Mapping[str, Any], *, kind: str = MODEL_KIND_CHAT,
                          enabled: bool = True, default: bool = False,
                          source: str = SOURCE_MANUAL, top_p: bool = True,
                          embedding_dimension: int | None = None,
                          embedding_max_chars: int | None = None,
                          id: str | None = None, sort_order: int = 0) -> ModelRow:
    """A ``ModelRow`` from a catalog row in its dict shape (tooling and tests)."""
    return ModelRow(
        model_id=str(entry["model_id"]),
        provider=str(entry["provider"]),
        provider_kind=str(entry["kind"]),
        kind=kind,
        label=str(entry["label"]),
        api_model_name=str(entry["api_model_name"]),
        base_url=entry.get("base_url"),
        credential_provider=str(entry["credential_provider"]),
        tools=bool(entry.get("tools", True)),
        streaming=bool(entry.get("streaming", True)),
        vision=bool(entry.get("vision", False)),
        temperature=bool(entry.get("temperature", True)),
        top_p=top_p,
        default_max_tokens=int(entry.get("default_max_tokens", DEFAULT_RUNTIME_MAX_TOKENS)),
        max_output_tokens=entry.get("max_output_tokens"),
        default_judge_max_tokens=entry.get("default_judge_max_tokens"),
        embedding_dimension=embedding_dimension,
        embedding_max_chars=embedding_max_chars,
        enabled=enabled,
        default=default,
        source=source,
        id=id,
        sort_order=sort_order,
    )


def provider_row_from_legacy(name: str, row: Mapping[str, Any], *, enabled: bool = True,
                             id: str | None = None,
                             probe_state: str = "never") -> ProviderRow:
    return ProviderRow(
        name=name,
        kind=str(row["kind"]),
        label=str(row["label"]),
        base_url=row.get("base_url"),
        credential_provider=str(row["credential_provider"]),
        ssm_parameter=row.get("ssm_parameter"),
        api_key_env=row.get("api_key_env"),
        enabled=enabled,
        id_prefix=str(row.get("id_prefix", "")),
        id=id,
        probe_state=probe_state,
    )


@dataclass(frozen=True)
class Catalog:
    """An immutable snapshot of the registry. ``models`` insertion order = picker order
    (`sort_order`). ``version`` is the journal id (`max(model_catalog_changes.id)`; 0 for an
    empty registry). ``workspace_disabled`` carries the per-workspace enable flags
    (absent = enabled).

    The dict views are computed once per snapshot and cached, so `providers()[name]` keeps
    returning the same dict object across calls (call sites compare with ``is``)."""

    version: int
    providers: dict[str, ProviderRow]
    models: dict[str, ModelRow]
    workspace_disabled: dict[str, frozenset[str]] = field(default_factory=dict)
    # The ledger CONTENT stamp (`model_registry.content_stamp` — every
    # catalog-shaping row, personal-scope ones included) the snapshot was built from; what the
    # 30 s refresher compares, so a member's personal provider reaches a second process even
    # though `version` (the catalog version presets / deployments compare against) did not move
    revision: int = 0
    _cache: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    # ── derived views (cached) ──
    def _cached(self, key: str, build: Callable[[], Any]) -> Any:
        try:
            return self._cache[key]
        except KeyError:
            value = self._cache[key] = build()
            return value

    def chat_models(self) -> dict[str, ModelRow]:
        """Every chat row (enabled or not — stored specs on a disabled row keep parsing)."""
        return self._cached("chat_models", lambda: {
            mid: row for mid, row in self.models.items() if row.kind == MODEL_KIND_CHAT})

    def embedding_models(self) -> dict[str, ModelRow]:
        return self._cached("embedding_models", lambda: {
            mid: row for mid, row in self.models.items() if row.kind == MODEL_KIND_EMBEDDING})

    def allowed_ids(self) -> tuple[str, ...]:
        """The chat rows' ids in catalog order."""
        return self._cached("allowed_ids", lambda: tuple(self.chat_models()))

    def legacy_providers(self) -> dict[str, dict[str, Any]]:
        return self._cached("legacy_providers", lambda: {
            name: row.legacy() for name, row in self.providers.items()})

    def legacy_models(self) -> dict[str, dict[str, Any]]:
        return self._cached("legacy_models", lambda: {
            mid: row.legacy() for mid, row in self.chat_models().items()})

    def legacy_capabilities(self) -> dict[str, dict[str, Any]]:
        return self._cached("legacy_capabilities", lambda: {
            mid: row.legacy_capabilities() for mid, row in self.chat_models().items()})

    def legacy_default_max_tokens(self) -> dict[str, int]:
        return self._cached("legacy_default_max_tokens", lambda: {
            mid: row.default_max_tokens for mid, row in self.chat_models().items()})

    # ── lookups ──
    def provider_of(self, model_id: str) -> ProviderRow | None:
        row = self.models.get(model_id)
        return self.providers.get(row.provider) if row else None

    def default_chat_model(self) -> ModelRow | None:
        for row in self.chat_models().values():
            if row.default:
                return row
        return None

    def embedding_model(self) -> ModelRow | None:
        """The active embedding row: the enabled default, else the first enabled one."""
        rows = [r for r in self.embedding_models().values() if r.enabled]
        for row in rows:
            if row.default:
                return row
        return rows[0] if rows else None

    def model_enabled(self, model_id: str, workspace_id: str | None = None) -> bool:
        """``model.enabled ∧ provider.enabled ∧ workspace flag ≠ false``. An id the
        snapshot does not know answers True — the catalog check refuses it first."""
        row = self.models.get(model_id)
        if row is None:
            return True
        if not row.enabled:
            return False
        provider = self.providers.get(row.provider)
        if provider is not None and not provider.enabled:
            return False
        if workspace_id is not None and model_id in self.workspace_disabled.get(
                workspace_id, frozenset()):
            return False
        return True

    def model_visible(self, model_id: str, principal: Principal | None) -> bool:
        """Whether ``principal`` may pick / render ``model_id`` — its provider
        is workspace-scope, or the principal's own personal provider, or the principal is an
        administrator. ``None`` (no principal) and an unknown id answer True (the catalog check
        refuses the latter first)."""
        if principal is None:
            return True
        provider = self.provider_of(model_id)
        return provider is None or principal.sees_provider(provider)

    def visible_model_ids(self, principal: Principal | None) -> tuple[str, ...]:
        return tuple(mid for mid in self.allowed_ids() if self.model_visible(mid, principal))

    def summary(self) -> str:
        chat = sum(1 for r in self.models.values() if r.kind == MODEL_KIND_CHAT)
        emb = sum(1 for r in self.models.values() if r.kind == MODEL_KIND_EMBEDDING)
        return (f"{len(self.providers)} provider(s) · {chat} chat · {emb} embedding "
                f"(catalog v{self.version})")


def extended(catalog: Catalog, *, providers: Mapping[str, ProviderRow] | None = None,
             models: Mapping[str, ModelRow] | None = None, version: int | None = None,
             revision: int | None = None) -> Catalog:
    """A new snapshot = ``catalog`` with the given provider / model rows added or replaced
    (a fresh derived-view cache; ``catalog`` itself is untouched). The way a test or a tool
    publishes a variant of the catalog:
    ``publish(extended(current(), models={fake: row}))``."""
    return Catalog(
        version=catalog.version if version is None else version,
        providers={**catalog.providers, **(providers or {})},
        models={**catalog.models, **(models or {})},
        workspace_disabled=dict(catalog.workspace_disabled),
        revision=catalog.revision if revision is None else revision,
    )


# The snapshot of an empty registry — and what `current()` answers before anything is
# published (a process that has not opened the ledger yet).
EMPTY_CATALOG = Catalog(version=0, providers={}, models={})


# ── the holder ───────────────────────────────────────────────────────────────────────
# `current()` is read on every `assert_model_*` / template render; it is a dict read plus,
# at most every REFRESH_TTL_S seconds, one call into the installed refresher (the registry's
# `SELECT max(id) FROM model_catalog_changes` stamp check). Writes publish
# in-process immediately; the stamp covers a second process (`make dev` reload).
REFRESH_TTL_S = 30.0
_lock = threading.RLock()
# ``None`` = nothing published yet: `current()` answers `EMPTY_CATALOG`
_current: Catalog | None = None
_refresher: Callable[[], Catalog | None] | None = None
_last_check: float = 0.0
_refreshing = False


def current() -> Catalog:
    """The published snapshot (refreshed through the installed refresher when its stamp
    is older than ``REFRESH_TTL_S``; fail-soft — a failing refresher keeps the snapshot)."""
    global _last_check, _refreshing
    if _refresher is not None and not _refreshing:
        now = time.monotonic()
        if now - _last_check >= REFRESH_TTL_S:
            with _lock:
                if not _refreshing and now - _last_check >= REFRESH_TTL_S:
                    _refreshing = True
                    _last_check = now
                    try:
                        fresh = _refresher()
                        if fresh is not None:
                            publish(fresh)
                    except Exception:  # noqa: BLE001 — never fail a request on a stamp check
                        log.warning("model catalog refresh failed; keeping v%d",
                                    0 if _current is None else _current.version,
                                    exc_info=True)
                    finally:
                        _refreshing = False
    return EMPTY_CATALOG if _current is None else _current


def publish(catalog: Catalog) -> Catalog:
    """Install ``catalog`` as the current snapshot (registry writes, startup)."""
    global _current, _last_check
    with _lock:
        _current = catalog
        _last_check = time.monotonic()
    return catalog


def set_refresher(fn: Callable[[], Catalog | None] | None) -> None:
    """Install the stamp-check refresher (`services/model_registry.install_refresher`);
    ``None`` uninstalls it. The next `current()` after ``REFRESH_TTL_S`` calls it."""
    global _refresher, _last_check
    with _lock:
        _refresher = fn
        _last_check = time.monotonic()


def force_refresh() -> Catalog:
    """Run the refresher now (tests, admin writes from another process)."""
    global _last_check
    with _lock:
        _last_check = -float("inf")
    return current()


def reset() -> None:
    """Back to nothing published, with no refresher — the hermetic suite's teardown."""
    global _current
    set_refresher(None)
    with _lock:
        _current = None


# ── a one-model snapshot for the render self-checks ──────────────────────────────────
PROBE_MODEL_ID = "probe.chat"
_PROBE_PROVIDER: dict[str, Any] = {
    "name": "probe", "kind": PROVIDER_OPENAI_COMPATIBLE, "label": "Probe",
    "base_url": "https://model-gateway.invalid/v1", "credential_provider": "launchpad-probe",
    "ssm_parameter": None, "api_key_env": None, "id_prefix": "probe.",
}


@contextmanager
def probe_catalog() -> Iterator[Catalog]:
    """Publish a snapshot with ONE chat model (`PROBE_MODEL_ID`) for the duration of the
    block and put the previous snapshot back afterwards. The template self-checks
    (`scripts/harness_template_check.py`, `python -m app.templates.strands_agent
    --render-smoke`) render a throwaway agent without a ledger, and nothing is built in to
    render it on. The endpoint is not resolvable and is never called."""
    global _current
    rows = build_model_catalog("chat", _PROBE_PROVIDER)
    probe = Catalog(
        version=1,
        providers={"probe": provider_row_from_legacy("probe", _PROBE_PROVIDER)},
        models={model_id: model_row_from_legacy(row) for model_id, row in rows.items()},
    )
    with _lock:
        previous = _current
        _current = probe
    try:
        yield probe
    finally:
        with _lock:
            _current = previous
