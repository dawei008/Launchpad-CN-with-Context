"""Provider registry — concrete providers register themselves on import
(``providers/__init__.py`` imports them for that side effect, the same pattern
``deployer/pipeline.register_method`` uses)."""

from __future__ import annotations

from typing import Any

from app.optimization.providers.base import PromptOptimizationProvider
from app.schemas import model_catalog
from app.schemas.agent import model_available

# CN: there is no AgentCore recommendation job; both self-built providers
# run on the evaluation worker. The router Literal mirrors this tuple.
DEFAULT_PROVIDER = "gepa_lite"
PROVIDER_IDS: tuple[str, ...] = ("gepa_lite", "harness_optimizer")

_PROVIDERS: dict[str, PromptOptimizationProvider] = {}


def register_provider(provider: PromptOptimizationProvider) -> None:
    _PROVIDERS[provider.id] = provider


def get_provider(provider_id: str | None) -> PromptOptimizationProvider:
    pid = provider_id or DEFAULT_PROVIDER
    try:
        return _PROVIDERS[pid]
    except KeyError:
        raise ValueError(f"unknown recommendation provider '{pid}'") from None


def provider_enabled(provider: PromptOptimizationProvider) -> bool:
    return bool(getattr(provider, "enabled", True))


def takes_target(provider: PromptOptimizationProvider) -> bool:
    """Whether the provider optimises toward a target evaluator."""
    return bool(getattr(provider, "target_evaluator", False))


def list_providers() -> list[PromptOptimizationProvider]:
    """In :data:`PROVIDER_IDS` order (the default first), then registration order."""
    order = {pid: i for i, pid in enumerate(PROVIDER_IDS)}
    return sorted(_PROVIDERS.values(), key=lambda p: (order.get(p.id, len(order)), p.id))


def describe_providers() -> list[dict[str, Any]]:
    """The console's discovery payload (no AWS call). ``enabled`` lets the picker grey
    out a provider the workspace has switched off (``harness_optimizer`` by default)."""
    return [
        {
            "id": p.id,
            "label": p.label,
            "requires_source": p.requires_source,
            "supports": list(p.supports),
            # CN additive: `available` = the model's provider is configured
            "models": [{**m, "available": model_available(str(m.get("model_id", "")))}
                       for m in p.models()],
            "default_model_id": p.default_model_id(),
            "enabled": provider_enabled(p),
            # additive: the provider optimises toward one target evaluator
            "target_evaluator": takes_target(p),
        }
        for p in list_providers()
    ]


def catalog_models() -> list[dict[str, str]]:
    """What a provider offers as its reflection model: the catalog's enabled chat models, in
    catalog order (``[]`` while no model is registered)."""
    snapshot = model_catalog.current()
    return [{"model_id": model_id, "label": row.label}
            for model_id, row in snapshot.chat_models().items()
            if snapshot.model_enabled(model_id)]


def default_model_id() -> str | None:
    """The `prompt_opt` model role, or ``None`` while the role has no usable model."""
    from app.services import model_roles

    return model_roles.resolve("prompt_opt") or None
