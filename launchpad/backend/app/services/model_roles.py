"""Model roles (a subset of upstream #275): which catalog model the
platform itself uses or pre-selects for each job, and the administrator's overrides.

Every role is a ``Settings`` field (env ``LAUNCHPAD_<FIELD>`` / ``launchpad.yaml``; empty
otherwise — no model is built in, so a role has one only once somebody chose it). An
administrator chooses one on Settings → Model Providers → *Model roles*; the choice is a
hub-global ``platform_settings`` ledger row (`key` = the Settings field). Precedence:
console override > env > launchpad.yaml > empty.

How an override reaches the consumers — which all read ``get_settings().<field>`` per call:
this module keeps a process-wide snapshot of the ledger's overrides and registers a hook with
``app.core.config`` that applies it to **every** freshly built ``Settings``.
``get_settings.cache_clear()`` is called at runtime (default-workspace resource writes, the
test suite), and without the hook each clear would silently revert every override to env /
yaml / default. The snapshot is loaded from the ledger at startup (``load_overrides``) and
replaced on every set / clear, which also updates the cached ``Settings`` in place, so a
write takes effect without a restart. ``effective()`` re-syncs from the ledger when its rows
differ from the snapshot (a second process wrote), so the admin page is always current.

A role accepts only a model that is **in the catalog and enabled** (disable semantics —
model row, provider, hub-wide) and, for a role that runs tools, whose capabilities include
tool use; anything else is 422 ``models.model_not_allowed {role, model_id, reason}``. The
effective role values are referrers of the registry (`model_registry.referrers`), so a model a
role points at can neither be deleted nor disabled (409 ``model.in_use``) until the role is
repointed. Every set / reset writes one ``model_catalog_changes`` row (``model_role.set`` /
``model_role.reset`` — audit-only, never a catalog version: a role changes nothing a rendered
runtime or a picker's option list could observe).

**A role nobody chose follows `agent_default`.** An environment installed by the
guide has one chat model and two roles chosen (`agent_default`, `embedding`); every other
chat role then uses the `agent_default` model — `value()` is the one rule, `resolve()` and
every reader go through it, `effective()` says so per row (`follows`). `judge_fallback`
(empty = no retry) and `embedding` do not follow. A followed judge is not an
administrator's choice of judge: no acceptance is asked or journalled, and its row carries
the `calibration` of the model in effect like any other read.

Not ported from upstream: the Claude SDK / fallback /
codex roles, the price table and the GPT-6 default. There is no ``assistant`` role either:
the system presets follow ``agent_default`` at install / repair time.

The ``judge`` role is the one whose model has a measured record: the builtin judges are
calibrated per (judge prompts, model) pair (``evaluation/judge_calibration``). Every read of
the role says whether this build's prompts were calibrated with its model (``calibration``),
and a write that points it at a model that was not is refused with 409
``model_role.judge_uncalibrated`` until the administrator repeats it with
``accept_uncalibrated`` — the journal row keeps that acceptance. Nothing is refused for
good: a new gateway model can be chosen first and calibrated afterwards.

Every platform model
choice is a role: ``memory_extract`` (the extraction Lambda's summariser) is a
Settings-backed role, and
``embedding`` is the registry's ACTIVE embedding row (`schemas.agent.active_embedding`): no
Settings field, listed by ``effective()`` and changed through the registry's own guarded
default flip (`model_registry.update_model(..., {"is_default": True})` — 409
``embedding.reindex_required`` while any vector index holds documents, never weakened).
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings, register_settings_hook
from app.core.errors import AppError
from app.models.model_registry import PlatformSetting
from app.schemas import model_catalog as mc

E_UNKNOWN_ROLE = "models.unknown_role"
E_MODEL_NOT_ALLOWED = "models.model_not_allowed"
E_JUDGE_UNCALIBRATED = "model_role.judge_uncalibrated"

OP_SET = "model_role.set"
OP_RESET = "model_role.reset"


@dataclass(frozen=True)
class Role:
    name: str  # the API name (`agent_default`, `judge`, …)
    field: str  # the `Settings` field it reads (= the `platform_settings` key); "" = none
    # The role runs an agent / tool loop, so its model must support tool use.
    needs_tools: bool = False
    # "" is a valid value (judge fallback = none).
    allow_empty: bool = False
    # `chat` (a Settings-backed role) or `embedding` (the registry's active row)
    kind: str = mc.MODEL_KIND_CHAT

    @property
    def follows_default(self) -> bool:
        """A chat role nobody chose a model for uses the `agent_default` role's: an
        environment with one chat model registered works without a second step. Not the
        embedding role (not a chat model), not a role whose empty value means something
        (`judge_fallback`: no retry), and not `agent_default` itself."""
        return (self.kind == mc.MODEL_KIND_CHAT and not self.allow_empty
                and self.name != FOLLOWED)


# the role every other chat role falls back to (`Role.follows_default`)
FOLLOWED = "agent_default"

ROLES: tuple[Role, ...] = (
    # the backend default of a spec without `model_id` + the V2 wizard pre-selection
    Role("agent_default", "agent_default_model_id", needs_tools=True),
    # strands_evals judge (`services/strands_eval`, `evaluation/judge_budget.py`)
    Role("judge", "eval_judge_model_id"),
    # reserved — stored, served, referenced; no consumer falls back to it in this build
    Role("judge_fallback", "eval_judge_fallback_model_id", allow_empty=True),
    # the insights FailureAnalysis detector's judge — its root-cause step forces a
    # structured-output tool call, so it must support tools
    Role("failure_detection", "eval_failure_detection_model_id", needs_tools=True),
    # simulated-user actor of persona scenarios (forced tool choice)
    Role("actor", "eval_actor_model_id", needs_tools=True),
    # the recommendation providers' default reflection model
    Role("prompt_opt", "prompt_opt_default_model_id"),
    # the memory extraction summariser (hub names it in every `memory_extract`
    # message; the Lambda uses it — its input limit bounds one extraction)
    Role("memory_extract", "memory_extract_model_id"),
)
# the ACTIVE embedding row of the registry — not a Settings field. Listed with
# the roles, saved through the registry's guarded default flip (see `set_override`).
EMBEDDING_ROLE = Role("embedding", "", kind=mc.MODEL_KIND_EMBEDDING)
# the roles whose model reads the calibrated judge prompts (`evaluation/judge_calibration`)
CALIBRATED_ROLES: frozenset[str] = frozenset({"judge"})
ROLE_BY_NAME = {r.name: r for r in (*ROLES, EMBEDDING_ROLE)}
ROLE_BY_FIELD = {r.field: r for r in ROLES}
FIELDS: tuple[str, ...] = tuple(r.field for r in ROLES)


def role(name: str) -> Role:
    found = ROLE_BY_NAME.get(name)
    if found is None:
        raise AppError(E_UNKNOWN_ROLE, f"unknown model role {name!r} (roles: "
                       + ", ".join(ROLE_BY_NAME) + ")", {"role": name}, status_code=404)
    return found


def _refuse(r: Role, model_id: str, reason: str, why: str) -> AppError:
    return AppError(E_MODEL_NOT_ALLOWED, f"{r.name}: {model_id!r} {why}",
                    {"role": r.name, "model_id": model_id, "reason": reason}, status_code=422)


def validate(r: Role, model_id: str, catalog: mc.Catalog | None = None) -> str:
    """The value a role may take: ``""`` only where allowed; otherwise an **enabled chat
    row** of the catalog (model + provider enabled, hub-wide — the per-workspace flags are a
    member-side picker rule, not a platform one) that supports tools when the role runs
    them. 422 ``models.model_not_allowed {role, model_id, reason}`` otherwise."""
    value = (model_id or "").strip()
    if not value:
        if r.allow_empty:
            return ""
        raise _refuse(r, value, "empty", "needs a model id")
    snapshot = catalog if catalog is not None else mc.current()
    row = snapshot.models.get(value)
    if row is None:
        raise _refuse(r, value, "not_in_catalog",
                      "is not in the model catalog (Settings → Model Providers)")
    if row.kind != r.kind:
        # the embedding role takes embedding rows only; every other role a chat row
        reason = "not_chat" if r.kind == mc.MODEL_KIND_CHAT else f"not_{r.kind}"
        raise _refuse(r, value, reason, f"is a {row.kind} row, not a {r.kind} model")
    if not snapshot.model_enabled(value):
        raise _refuse(r, value, "disabled",
                      "is disabled in the model registry (model or provider) — enable it first")
    # A platform role runs for every member — a model of someone's PERSONAL
    # provider can never be the platform's; share the provider (scope: workspace) first
    if not snapshot.model_visible(value, mc.WORKSPACE_ONLY):
        raise _refuse(r, value, "personal_scope",
                      "belongs to a personal provider — the platform's roles accept "
                      "workspace-scope (shared) providers only; share it first")
    if r.needs_tools and not row.tools:
        raise _refuse(r, value, "no_tool_use",
                      "does not support tool use, and this role runs tools")
    return value


def _default_problem(r: Role, default: str) -> str | None:
    """The reason the env / yaml default is NOT a value the role
    may take today (`disabled`, `not_in_catalog`, …), or None when it is usable — or when
    there is none (an empty default is "no model chosen", not a broken one)."""
    if not default:
        return None
    try:
        validate(r, default)
    except AppError as exc:
        return str((exc.detail or {}).get("reason") or "disabled")
    return None


# ── the override snapshot + the get_settings hook ───────────────────────────

logger = logging.getLogger("launchpad.model_roles")

_LOCK = threading.RLock()
_overrides: dict[str, str] = {}
# The role values of one Settings object BEFORE any override was put on it, i.e. what env /
# launchpad.yaml / the defaults resolve to: what a reset returns to.
_baseline: tuple[Settings | None, dict[str, str]] = (None, {})


def _values(settings: Settings) -> dict[str, str]:
    return {field: str(getattr(settings, field, "") or "") for field in FIELDS}


def _record_baseline(settings: Settings) -> dict[str, str]:
    global _baseline
    _baseline = (settings, _values(settings))
    return _baseline[1]


def _baseline_of(settings: Settings) -> dict[str, str]:
    # Every in-place application goes through here first, so an object without a recorded
    # baseline (cached before this module registered its hook) carries no override yet and
    # its current values ARE the baseline.
    global _baseline
    owner, values = _baseline
    if owner is settings:
        return values
    if owner is None:
        return _record_baseline(settings)
    # A sibling: two threads missed the cleared cache at once, both builds went through the
    # hook (the last one recorded the baseline), and lru_cache kept the other. Its overridden
    # fields already carry the override, so their baseline is the sibling's — built from the
    # same env / yaml — not their current value (which would make a reset a no-op and report
    # the override as the default).
    current = _values(settings)
    for field in _overrides:
        if field in values:
            current[field] = values[field]
    _baseline = (settings, current)
    return current


def _apply_snapshot(settings: Settings) -> None:
    """The ``get_settings`` hook: a freshly built Settings gets the overrides."""
    with _LOCK:
        _record_baseline(settings)
        for field, value in _overrides.items():
            setattr(settings, field, value)


register_settings_hook(_apply_snapshot)


def _sync(new: dict[str, str]) -> None:
    """Replace the snapshot and bring the cached Settings in line, in place."""
    global _overrides
    with _LOCK:
        if get_settings.cache_info().currsize == 0:
            # Cold cache: the next build applies the snapshot through the hook. Building one
            # here would bake in whatever env happens to be set now.
            _overrides = dict(new)
            return
        settings = get_settings()
        baseline = _baseline_of(settings)
        for field in _overrides.keys() - new.keys():
            setattr(settings, field, baseline[field])
        for field, value in new.items():
            setattr(settings, field, value)
        _overrides = dict(new)


def _rows(db: Session) -> dict[str, PlatformSetting]:
    return {row.key: row for row in db.query(PlatformSetting).filter(
        PlatformSetting.key.in_(list(FIELDS)))}


def load_overrides(db: Session) -> None:
    """(Re)load the snapshot from the ledger — at startup, after ``init_db``."""
    _sync({key: str(row.value or "") for key, row in _rows(db).items()})


def reset_overrides() -> None:
    """Drop the in-process snapshot (tests; the ledger is not touched)."""
    _sync({})


def ensure_loaded(db: Session) -> None:
    """Bring this process's snapshot in line with the ledger when they differ:
    a process that never ran ``load_overrides`` — the bootstrap CLI installing
    the evaluation worker, a second API process — would otherwise resolve every role to env /
    yaml / built-in and, for a role-following preset, re-publish it on the wrong model. One
    small query; a no-op when nothing moved."""
    stored = {key: str(row.value or "") for key, row in _rows(db).items()}
    with _LOCK:
        if stored != _overrides:
            _sync(stored)


def own(name: str, settings: Settings | None = None) -> str:
    """What was chosen for ``name`` itself (override > env > yaml), ``""`` when nothing was."""
    r = role(name)
    return str(getattr(settings or get_settings(), r.field, "") or "").strip()


def value(name: str, settings: Settings | None = None) -> str:
    """THE fallback rule, in one place: the role's own model, else — for a role that
    follows (`Role.follows_default`) — the `agent_default` role's. ``""`` when neither was
    chosen. No catalog check (`resolve` adds it): what a reader asks instead of reading
    ``settings.<field>``, so no reader spells the rule out itself."""
    chosen = own(name, settings)
    if chosen or not role(name).follows_default:
        return chosen
    return own(FOLLOWED, settings)


def follows(name: str, settings: Settings | None = None) -> str | None:
    """``"agent_default"`` while ``name`` has no model of its own and takes that role's."""
    return FOLLOWED if role(name).follows_default and not own(name, settings) else None


def resolve(name: str) -> str:
    """The model a consumer should use for ``name`` NOW: the effective value when the catalog
    accepts it, else the role's env / yaml default when THAT is accepted (one WARNING per
    change), else the effective value unchanged (nothing better exists — `default_disabled`
    flags it on the roles view). A role without a model of its own is resolved as the
    `agent_default` role (`value`). ``""`` while no model was chosen for either: the consumer
    refuses with a message naming the Model roles tab (`schemas.agent.assert_model_allowed`)."""
    r = role(name)
    settings = get_settings()
    value = str(getattr(settings, r.field, "") or "").strip()
    if r.allow_empty and not value:
        return value
    if not value and r.follows_default:
        return resolve(FOLLOWED)
    try:
        validate(r, value)
        return value
    except AppError as exc:
        reason = str((exc.detail or {}).get("reason") or "disabled")
    with _LOCK:
        default = str(_baseline_of(settings).get(r.field, "") or "").strip()
    if default and default != value and _default_problem(r, default) is None:
        _warn_once(f"{r.name}:{value}->{default}",
                   "model role %s: %r is %s — using the default %r until the role is repointed",
                   r.name, value, reason, default)
        return default
    return value


# what the Model roles tab calls each role (English; the console says it in its own words)
LABELS = {
    "agent_default": "Agent default", "judge": "Evaluation judge",
    "judge_fallback": "Judge fallback", "failure_detection": "Failure-detection judge",
    "actor": "Persona actor", "prompt_opt": "Prompt optimizer",
    "memory_extract": "Memory extraction", "embedding": "Embedding",
}


def require(name: str, *, or_else: str = "") -> str:
    """The model of ``name`` for a feature that cannot work without one, asked BEFORE the
    feature does anything: 422 ``model.none_registered`` while no model is registered at
    all, 422 ``model.default_unset {role, follows}`` — the code every "no model named and no
    default chosen" refusal has — while neither the role nor the role it follows has one.
    The answer names the role and the tab, never a failed job or a validation text.
    ``or_else`` is the caller's other way out ("name a `judge_model_id`")."""
    from app.schemas.agent import (
        MODEL_DEFAULT_UNSET_CODE,
        MODEL_PROVIDERS_PAGE,
        ModelRefusal,
        assert_model_allowed,
    )

    r = role(name)
    model = resolve(name)
    if model:
        return model
    try:
        assert_model_allowed(model, name)
    except ModelRefusal as exc:
        if exc.code == MODEL_DEFAULT_UNSET_CODE:
            followed = (f" and neither has the {LABELS[FOLLOWED]} role it follows"
                        if r.follows_default else "")
            raise AppError(
                MODEL_DEFAULT_UNSET_CODE,
                f"the {LABELS[r.name]} model role has no model{followed} — "
                + (f"{or_else}, or " if or_else else "")
                + f"have an administrator choose it under {MODEL_PROVIDERS_PAGE} → Model roles",
                {"role": r.name, "follows": FOLLOWED if r.follows_default else None},
                status_code=422) from exc
        raise AppError(exc.code, exc.reason, {"role": r.name}, status_code=422) from exc
    return model  # pragma: no cover — an empty id is always refused above


_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: Any) -> None:
    with _LOCK:
        if key in _warned:
            return
        _warned.add(key)
    logger.warning(message, *args)


def overrides() -> dict[str, str]:
    with _LOCK:
        return dict(_overrides)


# ── reads + writes ──────────────────────────────────────────────────────────


def _iso(value: datetime | None) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def effective(db: Session) -> list[dict[str, Any]]:
    """Every role: its effective model, what a reset returns to, and who overrode it. Re-syncs
    the snapshot when the ledger rows differ from it (a second process wrote)."""
    rows = _rows(db)
    stored = {key: str(row.value or "") for key, row in rows.items()}
    with _LOCK:
        if stored != _overrides:
            _sync(stored)
        settings = get_settings()
        baseline = _baseline_of(settings)
        out = []
        for r in ROLES:
            row = rows.get(r.field)
            out.append({
                "role": r.name,
                "field": r.field,
                "model_id": value(r.name, settings),
                # the role has no model of its own: `model_id` is the followed role's
                "follows": follows(r.name, settings),
                "default": str(baseline.get(r.field, "") or "").strip(),
                "overridden_by": (row.updated_by or "") if row is not None else None,
                "updated_at": _iso(row.updated_at) if row is not None else None,
                "needs_tools": r.needs_tools,
                "allow_empty": r.allow_empty,
                # the value a reset would return to is not usable right now
                "default_disabled": _default_problem(
                    r, str(baseline.get(r.field, "") or "").strip()) is not None,
                "kind": r.kind,
                # of the model in effect — a followed one was never accepted by anybody
                # (the 409 of `set_override` is for a judge an administrator names)
                "calibration": calibration_of(r, value(r.name, settings)),
            })
        out.append(_embedding_row(db))
    return out


def calibration_of(r: Role, model_id: str) -> dict[str, Any] | None:
    """Whether this build's judge prompts were calibrated with the role's model
    (``judge_calibration.status``); None for a role that reads no calibrated prompt."""
    if r.name not in CALIBRATED_ROLES:
        return None
    from app.evaluation import judge_calibration

    return judge_calibration.status(model_id)


def _embedding_row(db: Session) -> dict[str, Any]:
    """The registry's ACTIVE embedding row as a role row. `model_id` = the active
    row (`schemas.agent.active_embedding`; `""` while no embedding model is registered),
    `default` = `""` (nothing is built in to return to), `overridden_by` = who made the row
    the active one (the Model row's `updated_by`)."""
    from sqlalchemy import select

    from app.models.model_registry import Model

    active = mc.current().embedding_model()
    model_id = active.model_id if active else ""
    overridden = bool(model_id)
    row = db.scalar(select(Model).where(Model.model_id == model_id)) if overridden else None
    return {
        "role": EMBEDDING_ROLE.name,
        "field": "",
        "model_id": model_id,
        "follows": None,
        "default": "",
        "overridden_by": ((row.updated_by if row is not None else None) or "") if overridden
        else None,
        "updated_at": _iso(row.updated_at) if row is not None else None,
        "needs_tools": False,
        "allow_empty": False,
        "default_disabled": False,
        "kind": EMBEDDING_ROLE.kind,
        "calibration": None,
    }


def _set_active_embedding(db: Session, model_id: str, actor: str) -> dict[str, Any]:
    """The embedding "override" IS the registry's default flip — the same
    `model_registry.update_model(..., {"is_default": True})` the model table uses, so
    `embedding_guard` (409 `embedding.reindex_required` while a vector index holds
    documents) and the `model.update` journal / catalog version apply unchanged."""
    from sqlalchemy import select

    from app.models.model_registry import Model, ModelProvider
    from app.services import model_registry

    value = validate(EMBEDDING_ROLE, model_id)
    row = db.scalar(select(Model).where(Model.model_id == value))
    if row is None:  # pragma: no cover — validate() proved the catalog knows it
        raise _refuse(EMBEDDING_ROLE, value, "not_in_catalog", "is not a registry row")
    if not row.is_default:
        provider = db.get(ModelProvider, row.provider_id)
        model_registry.update_model(db, provider, row, {"is_default": True}, actor)
    return _embedding_row(db)


def _one(db: Session, name: str) -> dict[str, Any]:
    return next(item for item in effective(db) if item["role"] == name)


def require_calibrated(r: Role, model_id: str, accepted: bool) -> dict[str, Any] | None:
    """The calibration status of ``model_id`` for a role that needs one — refused with 409
    ``model_role.judge_uncalibrated`` when this build's judge prompts were never calibrated
    with it and the caller did not accept that in so many words."""
    status = calibration_of(r, model_id)
    if status is None or status["state"] != "uncalibrated" or accepted:
        return status
    from app.evaluation import judge_calibration

    calibrated = judge_calibration.calibrated_models()
    raise AppError(
        E_JUDGE_UNCALIBRATED,
        f"{r.name}: the builtin judges of this build were not calibrated with {model_id!r} "
        f"(judge fingerprint {status['fingerprint']}), so nobody has measured how often it "
        "passes a wrong answer or fails a right one. Calibrated: "
        + (", ".join(calibrated) or "no model yet")
        + ". Choose one of those, or repeat the request with accept_uncalibrated=true and "
        "run `make judge-calibration JUDGES=" + model_id + "` for it.",
        {"role": r.name, "model_id": model_id, "fingerprint": status["fingerprint"],
         "calibrated_models": calibrated}, status_code=409)


def set_override(db: Session, name: str, model_id: str, actor: str, *,
                 accept_uncalibrated: bool = False) -> dict[str, Any]:
    """Validate, store the row, re-apply the snapshot, journal ``model_role.set``."""
    from app.services import model_registry

    r = role(name)
    if r is EMBEDDING_ROLE:
        return _set_active_embedding(db, model_id, actor)
    value = validate(r, model_id)
    calibration = require_calibrated(r, value, accept_uncalibrated)
    before = _one(db, r.name)
    row = db.get(PlatformSetting, r.field)
    if row is None:
        row = PlatformSetting(key=r.field)
        db.add(row)
    row.value, row.updated_by, row.updated_at = value, (actor or "")[:64], datetime.now(UTC)
    db.flush()
    after: dict[str, Any] = {"field": r.field, "model_id": value, "overridden_by": actor}
    if calibration is not None:
        # the audit trail says what was known when the judge changed
        after["calibration"] = calibration["state"]
        after["judge_fingerprint"] = calibration["fingerprint"]
        if calibration["state"] == "uncalibrated":
            after["accepted_uncalibrated"] = True
    model_registry._journal(db, OP_SET, actor, r.name,
                            {"field": r.field, "model_id": before["model_id"],
                             "overridden_by": before["overridden_by"]}, after)
    db.commit()
    load_overrides(db)
    return _one(db, r.name)


def clear_override(db: Session, name: str, actor: str) -> dict[str, Any]:
    """Drop the override (a no-op without one — nothing journaled), back to the env / yaml
    value or, without one, to no model; journals ``model_role.reset``."""
    from app.services import model_registry

    r = role(name)
    if r is EMBEDDING_ROLE:
        # the active embedding row IS the role and nothing is built in to return to
        raise AppError(E_MODEL_NOT_ALLOWED, "embedding: there is no default embedding model "
                       "to return to — choose another embedding model instead",
                       {"role": r.name, "model_id": "", "reason": "no_default",
                        "suggest": "repoint"}, status_code=422)
    row = db.get(PlatformSetting, r.field)
    if row is not None:
        before = _one(db, r.name)
        # never hand the role a default that is disabled / gone
        problem = _default_problem(r, before["default"])
        if problem is not None:
            raise AppError(E_MODEL_NOT_ALLOWED, f"{r.name}: the configured default "
                           f"{before['default']!r} is {problem} — repoint the role instead of "
                           "resetting it", {"role": r.name, "model_id": before["default"],
                                            "reason": problem, "suggest": "repoint"},
                           status_code=422)
        db.delete(row)
        db.flush()
        model_registry._journal(db, OP_RESET, actor, r.name,
                                {"field": r.field, "model_id": before["model_id"],
                                 "overridden_by": before["overridden_by"]},
                                {"field": r.field, "model_id": before["default"],
                                 "overridden_by": None})
        db.commit()
    load_overrides(db)
    return _one(db, r.name)
