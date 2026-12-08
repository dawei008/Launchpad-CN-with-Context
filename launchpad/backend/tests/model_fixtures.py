"""The model providers the hermetic suite runs on.

Nothing is built in: a fresh ledger has no provider, no model and no role default, and a
real environment gets them from an administrator on Settings → Model Providers. The suite
therefore runs as an environment whose administrator has done that:

* **the suite's model gateway** (`modelgw`, an OpenAI-compatible provider with four chat rows
  and one embedding row) is always there — published as the snapshot a test reads before any
  app is built, and written to the ledger whenever an app is built on an empty registry
  (`conftest.py` wraps `model_registry.publish_from_ledger`). The role defaults of the suite
  environment (`LAUNCHPAD_AGENT_DEFAULT_MODEL_ID` …, set in `conftest.py`) point at its rows.
  A test of the truly empty state opts out with `@pytest.mark.empty_registry`.
* **a second provider** (`litellm`, four chat rows) for the tests that need more than one —
  picked by the autouse `litellm_marker` fixture (`conftest.py`) from `@pytest.mark.litellm` /
  `pytestmark = pytest.mark.litellm`:

  * **snapshot** — a test that never builds the app reads the holder: `publish_litellm()`
    publishes `current()` + the provider + its rows (`extended()`).
  * **registry** — a test with the `client` fixture, or marked `litellm(registry=True)`:
    `register_litellm()` goes through `model_registry.create_provider` / `create_model` —
    the admin path, journaled, published.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from sqlalchemy import func, select

from app.models.model_registry import Model, ModelCatalogChange, ModelProvider
from app.schemas import model_catalog as mc
from app.services import model_registry

# ── the suite's model gateway ────────────────────────────────────────────────────────
MODELGW = "modelgw"
MODELGW_BASE_URL = "https://model-gateway.example/v1"
MODELGW_SSM = "launchpad-modelgw-t1-api-key"
MODELGW_ENV = "LAUNCHPAD_MODELGW_API_KEY"
MODELGW_CREDENTIAL = "launchpad-modelgw-t1"
MODELGW_PROVIDER: dict[str, Any] = {
    "name": MODELGW,
    "kind": mc.PROVIDER_OPENAI_COMPATIBLE,
    "label": "Model Gateway",
    "base_url": MODELGW_BASE_URL,
    "credential_provider": MODELGW_CREDENTIAL,
    "ssm_parameter": MODELGW_SSM,
    "api_key_env": MODELGW_ENV,
    "id_prefix": "modelgw.",
}
GW_GLM = "modelgw.glm-5.3"  # the default chat model and most roles
GW_KIMI = "modelgw.kimi-k3"  # vision, refuses `temperature`; the failure-detection role
GW_GLM5 = "modelgw.glm-5"
GW_KIMI25 = "modelgw.kimi-k2.5"
GW_EMBEDDING = "modelgw.amazon.titan-embed-text-v2:0"
GW_EMBEDDING_API_NAME = "amazon.titan-embed-text-v2:0"
GW_EMBEDDING_DIMENSION = 1024
GW_EMBEDDING_MAX_CHARS = 8000
# The chat rows in the model-spec grammar (`model_catalog.parse_provider_models`).
MODELGW_MODELS = (
    "glm-5.3:max=16384+judge=4096,kimi-k3:vision+notemp+max=16384+judge=2048,"
    "glm-5:max=16384+judge=4096,kimi-k2.5:max=16384+judge=2048"
)
MODELGW_LABELS = {
    GW_GLM: "GLM 5.3 (Z.AI · global)",
    GW_KIMI: "Kimi K3 (Moonshot AI · global)",
    GW_GLM5: "GLM 5 (Z.AI · on-demand)",
    GW_KIMI25: "Kimi K2.5 (Moonshot AI · on-demand)",
    GW_EMBEDDING: "Titan Text Embeddings v2 (Amazon · global)",
}
# The role defaults of the suite environment — what an operator's env file would carry.
SUITE_ROLE_ENV = {
    "LAUNCHPAD_AGENT_DEFAULT_MODEL_ID": GW_GLM,
    "LAUNCHPAD_EVAL_JUDGE_MODEL_ID": GW_GLM,
    "LAUNCHPAD_EVAL_FAILURE_DETECTION_MODEL_ID": GW_KIMI,
    "LAUNCHPAD_EVAL_ACTOR_MODEL_ID": GW_GLM,
    "LAUNCHPAD_PROMPT_OPT_DEFAULT_MODEL_ID": GW_GLM,
    "LAUNCHPAD_MEMORY_EXTRACT_MODEL_ID": GW_GLM,
}
# False while a test marked `empty_registry` runs: no stand-in snapshot, no ledger rows.
suite_gateway_enabled = True


def modelgw_provider_row(**overrides: Any) -> mc.ProviderRow:
    row = mc.provider_row_from_legacy(MODELGW, MODELGW_PROVIDER)
    return dataclasses.replace(row, **overrides) if overrides else row


def modelgw_model_rows() -> dict[str, mc.ModelRow]:
    """The gateway's rows in catalog order: four chat rows (the first is the default), then
    the embedding row (active)."""
    rows: dict[str, mc.ModelRow] = {}
    entries = mc.build_model_catalog(MODELGW_MODELS, MODELGW_PROVIDER)
    for index, (model_id, entry) in enumerate(entries.items()):
        entry = {**entry, "label": MODELGW_LABELS[model_id]}
        rows[model_id] = mc.model_row_from_legacy(
            entry, default=model_id == GW_GLM, sort_order=index)
    rows[GW_EMBEDDING] = mc.ModelRow(
        model_id=GW_EMBEDDING, provider=MODELGW, provider_kind=mc.PROVIDER_OPENAI_COMPATIBLE,
        kind=mc.MODEL_KIND_EMBEDDING, label=MODELGW_LABELS[GW_EMBEDDING],
        api_model_name=GW_EMBEDDING_API_NAME, base_url=MODELGW_BASE_URL,
        credential_provider=MODELGW_CREDENTIAL, tools=False, streaming=False, vision=False,
        temperature=False, top_p=False, default_max_tokens=0, max_output_tokens=None,
        default_judge_max_tokens=None, embedding_dimension=GW_EMBEDDING_DIMENSION,
        embedding_max_chars=GW_EMBEDDING_MAX_CHARS, enabled=True, default=True,
        source=mc.SOURCE_MANUAL, sort_order=len(rows),
    )
    return rows


def suite_catalog() -> mc.Catalog:
    """The snapshot of a ledger holding the suite's gateway and nothing else."""
    return mc.Catalog(version=0, providers={MODELGW: modelgw_provider_row()},
                      models=modelgw_model_rows())


def seed_suite_registry(db=None, actor: str = "system") -> bool:
    """Write the suite's gateway into an EMPTY registry (one journal row, so the catalog
    version is 1 — what a first admin write gives) and publish. Idempotent: a ledger that
    already holds a provider is left alone. Returns whether rows were written."""
    from app.core.db import SessionLocal

    own = db is None
    db = db or SessionLocal()
    try:
        if not suite_gateway_enabled:
            return False
        if int(db.scalar(select(func.count(ModelProvider.id))) or 0) > 0:
            return False
        provider = ModelProvider(
            name=MODELGW, kind=mc.PROVIDER_OPENAI_COMPATIBLE, label=MODELGW_PROVIDER["label"],
            base_url=MODELGW_BASE_URL, credential_provider=MODELGW_CREDENTIAL,
            credential_ssm_parameter=MODELGW_SSM, credential_env=MODELGW_ENV, enabled=True,
            id_prefix=MODELGW_PROVIDER["id_prefix"], probe=dict(model_registry.PROBE_NEVER),
            created_by=None, created_by_name=None, scope=model_registry.SCOPE_WORKSPACE,
            updated_by=actor,
        )
        db.add(provider)
        db.flush()
        rows = modelgw_model_rows()
        for mrow in rows.values():
            db.add(Model(
                provider_id=provider.id, model_id=mrow.model_id,
                api_model_name=mrow.api_model_name, label=mrow.label, kind=mrow.kind,
                enabled=True, is_default=mrow.default, tools=mrow.tools,
                streaming=mrow.streaming, vision=mrow.vision, documents=mrow.documents,
                inference_params={"temperature": mrow.temperature, "top_p": mrow.top_p},
                default_max_tokens=mrow.default_max_tokens,
                max_output_tokens=mrow.max_output_tokens,
                default_judge_max_tokens=mrow.default_judge_max_tokens,
                embedding_dimension=mrow.embedding_dimension,
                embedding_max_chars=mrow.embedding_max_chars,
                source=mc.SOURCE_MANUAL,
                capability_sources=dict.fromkeys(mc.CAPABILITY_SOURCE_FIELDS, mc.SOURCE_MANUAL),
                probe=None,
                sort_order=mrow.sort_order, created_by=actor, updated_by=actor,
            ))
        db.add(ModelCatalogChange(
            operation="provider.create", actor=actor, target_id=provider.id, before=None,
            after={"providers": [MODELGW], "models": list(rows)},
            note="the suite's model gateway", scope=model_registry.SCOPE_WORKSPACE))
        db.commit()
        model_registry.refresh(db)
        return True
    finally:
        if own:
            db.close()


def seed_suite_catalog(db=None, actor: str = "system") -> mc.Catalog:
    """`seed_suite_registry`, then the snapshot the ledger publishes (a test that wants the
    version the registry stands at before its own writes)."""
    from app.core.db import SessionLocal

    own = db is None
    db = db or SessionLocal()
    try:
        seed_suite_registry(db, actor)
        return model_registry.refresh(db)
    finally:
        if own:
            db.close()


# ── a second provider, for the tests that need more than one ─────────────────────────
LITELLM = "litellm"
LITELLM_BASE_URL = "https://api.litellm.example/v1"
LITELLM_SSM = "launchpad-litellm-t1-api-key"
LITELLM_ENV = "LAUNCHPAD_LITELLM_API_KEY"
LITELLM_CREDENTIAL = "launchpad-litellm-t1"
# The provider row in the legacy `PROVIDERS` shape (what `provider_row_from_legacy` reads).
LITELLM_PROVIDER: dict[str, Any] = {
    "name": LITELLM,
    "kind": mc.PROVIDER_OPENAI_COMPATIBLE,
    "label": "LiteLLM",
    "base_url": LITELLM_BASE_URL,
    "credential_provider": LITELLM_CREDENTIAL,
    "ssm_parameter": LITELLM_SSM,
    "api_key_env": LITELLM_ENV,
    "id_prefix": "litellm.",
}
# The four chat rows, in the model-spec grammar (`model_catalog.parse_provider_models`).
LITELLM_MODELS = (
    "zai-org/GLM-5.3:tools,deepseek-ai/DeepSeek-V4-Pro:tools,Qwen/Qwen3.8-27B:tools,"
    "Pro/moonshotai/Kimi-K2.6:tools"
)
SF_GLM = "litellm.zai-org/GLM-5.3"


def litellm_entries(spec: str = LITELLM_MODELS) -> dict[str, dict[str, Any]]:
    """Legacy catalog rows (`MODEL_CATALOG` shape) of ``spec`` on the LiteLLM provider."""
    return {model_id: entry
            for model_id, entry in mc.build_model_catalog(spec, LITELLM_PROVIDER).items()
            if entry["provider"] == LITELLM}


def litellm_provider_row(**overrides: Any) -> mc.ProviderRow:
    row = mc.provider_row_from_legacy(LITELLM, LITELLM_PROVIDER)
    return dataclasses.replace(row, **overrides) if overrides else row


def litellm_catalog(base: mc.Catalog | None = None, spec: str = LITELLM_MODELS,
                        *, source: str = mc.SOURCE_MANUAL) -> mc.Catalog:
    """``base`` (default: the current snapshot) + the LiteLLM provider and rows."""
    base = base if base is not None else mc.current()
    start = len(base.models)
    models = {
        model_id: mc.model_row_from_legacy(entry, source=source, default=False,
                                           sort_order=start + index)
        for index, (model_id, entry) in enumerate(litellm_entries(spec).items())
    }
    # keep the embedding row last, as the seed and the registry list it
    embedding = {k: v for k, v in base.models.items() if v.kind == mc.MODEL_KIND_EMBEDDING}
    chat = {k: v for k, v in base.models.items() if v.kind != mc.MODEL_KIND_EMBEDDING}
    return mc.Catalog(
        version=base.version,
        providers={**base.providers, LITELLM: litellm_provider_row()},
        models={**chat, **models, **embedding},
        workspace_disabled=dict(base.workspace_disabled),
    )


def publish_litellm(spec: str = LITELLM_MODELS) -> mc.Catalog:
    """Snapshot path: publish `current()` + LiteLLM (tests without an app)."""
    return mc.publish(litellm_catalog(mc.current(), spec))


def register_litellm(db=None, spec: str = LITELLM_MODELS, *, actor: str = "tests",
                         enabled: bool = True):
    """Registry path: what an administrator does — `POST /api/settings/model-providers`
    with the SSM parameter name, then one `POST …/models` per row. The suite's gateway is
    written first, so the ledger holds both providers. Returns the provider row."""
    from app.core.db import SessionLocal

    own = db is None
    db = db or SessionLocal()
    try:
        seed_suite_registry(db, actor=actor)
        provider = model_registry.create_provider(db, {
            "name": LITELLM, "kind": mc.PROVIDER_OPENAI_COMPATIBLE,
            "label": LITELLM_PROVIDER["label"], "base_url": LITELLM_BASE_URL,
            "credential_ssm_parameter": LITELLM_SSM, "enabled": enabled,
        }, actor)
        for api_model_name, traits in mc.parse_provider_models(spec):
            overrides: dict[str, Any] = {
                "tools": bool(traits.get("tools", True)),
                "streaming": bool(traits.get("streaming", True)),
                "vision": bool(traits.get("vision", False)),
            }
            if "max" in traits:
                overrides["default_max_tokens"] = int(traits["max"])
            if "judge" in traits:
                overrides["default_judge_max_tokens"] = int(traits["judge"])
            model_registry.create_model(
                db, provider, {"api_model_name": api_model_name, "overrides": overrides}, actor)
        db.refresh(provider)
        return provider
    finally:
        if own:
            db.close()
