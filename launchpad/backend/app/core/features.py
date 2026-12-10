"""Feature registry for the CN build.

`FEATURES` is the closed set a console may show; `Settings.features` (core/config)
selects which of them this deployment enables. `feature_unavailable()` is the one
error every not-yet-implemented backend raises (routers return 503
``feature.unavailable`` until a backend is registered).
"""

from typing import Literal

from app.core.errors import AppError

Feature = Literal[
    "agents",
    "chat",
    "registry",
    "memory",
    "identity",
    "gateway",
    "observability",
    "workspaces",
    "users",
    "videos",
    "evaluation",
    "optimization",
    "policy",
]
FEATURES: tuple[str, ...] = (
    "agents",
    "chat",
    "registry",
    "memory",
    "identity",
    "gateway",
    "observability",
    "workspaces",
    "users",
    # hub-global tutorial video library (Help → Video introductions; its Manage tab)
    "videos",
    "evaluation",
    "optimization",
    # self-hosted Cedar Policy (engine + store + API; enforcement follows)
    "policy",
)
# Modules an earlier release had and this one does not. A deployment's own feature list
# (`LAUNCHPAD_FEATURES`, `features:` in the yaml) may still name one: it is dropped with a
# warning, never a reason for the backend not to start.
RETIRED_FEATURES: frozenset[str] = frozenset({"knowledge_bases"})  # 1.0.10


def feature_unavailable(feature: str) -> AppError:
    return AppError(
        "feature.unavailable",
        f"'{feature}' has no backend registered in this build",
        {"feature": feature},
        status_code=503,
    )
