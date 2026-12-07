"""The preset catalogue: what a system-managed agent *is*.

Pure data + pure functions — no ledger, no AWS. A preset is a platform-owned workload
rendered from one of the templates under ``app/templates`` and run as a bare
``zip_runtime`` Runtime; ``build_spec`` derives its server-owned ``AgentSpec`` from the
catalogue alone, so a client cannot smuggle anything into it through a request body.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.core import naming
from app.schemas.agent import AgentSpec, agent_default_model_id

# Every preset is deployed by the ``zip_runtime`` method (its code is its template).
METHOD = "zip_runtime"


@dataclass(frozen=True)
class SystemPreset:
    key: str  # ledger ``Agent.system_key`` and the API path segment
    name: str  # reserved ``Agent.name`` (AgentSpec name pattern)
    label: str
    description: str
    # The template's own version: the first half of the release tag
    # (``<version>-<digest12>``) an install pins on its job and its spec.
    version: str
    # ``app/templates/<template>``: what the zip pipeline renders for the preset (looked
    # up through ``Agent.system_key`` → ``PRESETS[key]``).
    template: str
    # The members ``AgentSpec`` requires of every agent; a template never reads them.
    system_prompt: str
    max_iterations: int = 1
    timeout_seconds: int = 900
    # The Runtime's ``lifecycleConfiguration`` ({idleRuntimeSessionTimeout, maxLifetime}
    # seconds).
    lifecycle: dict[str, int] | None = None
    # the unsuffixed name the preset's family is derived from (``name`` is this
    # plus the EnvName suffix). Every member of the family — the base itself and every
    # ``<base>-<suffix>`` — is reserved for ordinary agents (``reserved_for``): their
    # Runtime / role / S3 names are derived from the agent name and would collide with the
    # preset's across environments of one account. Empty = ``name``.
    base_name: str = ""
    # Statements the preset's execution role needs beyond the ordinary agent
    # policy (``agent_iam.policy_document``); ``(RoleContext, AgentSpec) -> [statement]``.
    extra_iam: Callable[[Any, AgentSpec], list[dict[str, Any]]] | None = None

    @property
    def method(self) -> str:
        return METHOD

    def resolved_model_id(self) -> str:
        """The model the preset's spec names, resolved NOW: the ``agent_default`` model
        role (the model-defaults page; ``""`` while that role has no model — an install is
        then refused). Never cached."""
        return agent_default_model_id()


# The evaluation worker — a bare ``zip_runtime``
# Runtime running the Strands evaluation engine asynchronously (one job per session,
# ``HealthyBusy`` up to 8 h). The reserved agent name carries the EnvName suffix so two
# environments in one account never share a Runtime; the Runtime name itself is derived by
# ``zip_runtime.sanitize_runtime_name``. Installed by the ``evaluation`` bootstrap stage
# and by ``POST /api/system-agents/eval-worker/install``; absent → 503
# ``evaluation.worker_missing`` on job submission only.
EVAL_WORKER_KEY = "eval-worker"
EVAL_WORKER_BASE_NAME = "launchpad-eval-worker"


def _import_eval_worker_iam(ctx: Any, spec: AgentSpec) -> list[dict[str, Any]]:
    from app.templates.eval_worker import preset_iam_statements

    return preset_iam_statements(ctx, spec)


def _eval_worker_version() -> str:
    from app.templates.eval_worker import EVAL_WORKER_VERSION

    return EVAL_WORKER_VERSION


EVAL_WORKER = SystemPreset(
    key=EVAL_WORKER_KEY,
    name=naming.suffixed(EVAL_WORKER_BASE_NAME, naming.current_env_name()),
    base_name=EVAL_WORKER_BASE_NAME,
    label="Evaluation worker",
    description=(
        "Platform-managed AgentCore Runtime that runs Launchpad's evaluation engine "
        "asynchronously: dataset replay against the target agent, span collection, "
        "Strands evaluators / detectors / optimizer with the judge model of the model roles, "
        "results streamed to the artifacts bucket. No chat, no tools, "
        "no memory."
    ),
    version=_eval_worker_version(),
    template="eval_worker",
    system_prompt="Launchpad evaluation worker (a job runner, not a conversational agent).",
    max_iterations=1,
    timeout_seconds=900,
    lifecycle={"idleRuntimeSessionTimeout": 300, "maxLifetime": 28800},
    extra_iam=_import_eval_worker_iam,
)

PRESETS: dict[str, SystemPreset] = {EVAL_WORKER.key: EVAL_WORKER}
RESERVED_AGENT_NAMES: frozenset[str] = frozenset(p.name for p in PRESETS.values())


def get_preset(key: str) -> SystemPreset | None:
    return PRESETS.get(key)


def family_base(preset: SystemPreset) -> str:
    """The unsuffixed name the preset's family is built on (``base_name`` or ``name``)."""
    return preset.base_name or preset.name


def reserved_for(name: str) -> SystemPreset | None:
    """The preset whose name family ``name`` falls in, or ``None`` for an ordinary name.

    Reserved, for every preset: its reserved name, its base name and every
    ``<base>-<suffix>`` variant (another environment's suffixed name on this host
    included). With only the env-suffixed name reserved, a member could create
    ``launchpad-eval-worker`` (the worker's base name) and its runtime / role / S3 names
    would collide with the preset family. Derived from ``PRESETS``, never a literal list.
    """
    for preset in PRESETS.values():
        base = family_base(preset)
        if name == preset.name or name == base or name.startswith(base + "-"):
            return preset
    return None


def is_reserved_name(name: str) -> bool:
    return reserved_for(name) is not None


def refuse_reserved_name(name: str) -> None:
    """422 ``agent.name_reserved {name, reserved_for}`` when ``name`` is in a preset's
    family — the one refusal every ordinary-agent creation boundary raises (``POST
    /api/agents``) before any row, claim or AWS call."""
    from app.core.errors import AppError

    preset = reserved_for(name)
    if preset is None:
        return
    raise AppError(
        "agent.name_reserved",
        f"'{name}' is reserved for the system-managed preset '{preset.key}' "
        f"(name family '{family_base(preset)}')",
        {"name": name, "reserved_for": preset.key},
        status_code=422,
    )


def build_spec(preset: SystemPreset) -> AgentSpec:
    """The server-owned spec for one preset.

    Everything comes from the catalogue. Memory is explicitly **disabled** — a job runner
    keeps nothing between sessions, so ``deployer.environment.runtime_environment``
    injects no ``LAUNCHPAD_MEMORY_ID`` and the execution role gets no memory grant.
    ``model_id`` is ``preset.resolved_model_id()`` — the ``agent_default`` model role as
    it stands at THIS call — so a changed default makes the re-derived spec
    differ from the stored one and a repair re-publishes. The template's release rides in
    the env: a changed template / engine library changes the desired spec, so the repair
    path redeploys it. The spec is validated by ``AgentSpec`` itself, so an
    unset model role raises here — before any row or AWS call — instead of failing inside
    the deploy job.
    """
    tpl = template_release(preset)
    return AgentSpec(
        name=preset.name,
        method=preset.method,
        env={tpl["env_key"]: tpl["tag"], **template_env(preset)},
        model_id=preset.resolved_model_id(),
        system_prompt=preset.system_prompt,
        # a template ships no tool, no skill bundle and no knowledge base — its code is
        # the template itself
        tools=[],
        skills=[],
        memory={"short_term": False, "long_term": False, "memory_id": None},
        max_iterations=preset.max_iterations,
        timeout_seconds=preset.timeout_seconds,
    )


def template_release(preset: SystemPreset) -> dict:
    """``{version, digest, files, tag, env_key}`` of the preset's template: what an install
    pins on its job (``payload.preset_bundle``) and, as the tag, on its spec."""
    if preset.template != "eval_worker":
        raise ValueError(f"preset '{preset.key}': unknown template {preset.template!r}")
    from app.templates import eval_worker

    rel = eval_worker.release()
    return {**rel, "tag": eval_worker.release_tag(rel), "env_key": eval_worker.RELEASE_ENV}


def template_env(preset: SystemPreset) -> dict[str, str]:
    """The settings-dependent env a template preset's spec carries (the eval
    worker's code-evaluator switch) — part of the desired spec, so a change redeploys."""
    if preset.template != "eval_worker":
        return {}
    from app.templates import eval_worker

    return eval_worker.spec_env()


def template_release_from_spec(spec: dict) -> str | None:
    """The release tag (``<version>-<digest12>``) a stored preset spec pins."""
    from app.templates.eval_worker import RELEASE_ENV

    return str((spec.get("env") or {}).get(RELEASE_ENV) or "") or None


def release_version_from_spec(spec: dict) -> str | None:
    """The version half of the template release a stored preset spec pins."""
    tag = template_release_from_spec(spec)
    if not tag:
        return None
    from app.templates.eval_worker import release_version

    return release_version(tag)
