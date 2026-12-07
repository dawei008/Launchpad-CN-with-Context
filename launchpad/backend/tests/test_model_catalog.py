"""The model catalog is what an administrator registered — nothing else — and the schema,
not IAM, is what refuses every other id.

The suite runs with one provider registered (the gateway of `tests/model_fixtures.py`); the
module is marked `litellm`, so every test also sees a second provider + its four rows, added
the same way. `@pytest.mark.empty_registry` tests are the fresh environment.
"""

import pytest
from pydantic import ValidationError

from app.schemas import agent as schema
from app.schemas.agent import (
    DEFAULT_RUNTIME_MAX_TOKENS,
    INFERENCE_PARAMS,
    MIN_MODEL_MAX_TOKENS,
    MODEL_NOT_ALLOWED_CODE,
    AgentSpec,
    allowed_model_ids,
    assert_model_allowed,
    default_runtime_max_tokens,
    inference_param_support,
    model_capabilities,
    model_default_max_tokens,
    supported_model_config,
    supports_native_images,
)
from tests.model_fixtures import GW_GLM as DEFAULT_MODEL_ID
from tests.model_fixtures import LITELLM_MODELS, LITELLM_PROVIDER, publish_litellm

pytestmark = pytest.mark.litellm

BASE = {"name": "catalog-probe", "method": "zip_runtime", "system_prompt": "p"}


@pytest.fixture(autouse=True)
def _builtin_snapshot():
    """A test that publishes a variant snapshot (there is no module-level overlay)
    must hand the next test the suite's table back."""
    from app.schemas import model_catalog

    yield
    model_catalog.reset()


# the gateway's four chat rows, in picker order
GATEWAY_IDS = ("modelgw.glm-5.3", "modelgw.kimi-k3", "modelgw.glm-5",
               "modelgw.kimi-k2.5")
N_GATEWAY = len(GATEWAY_IDS)
# the gateway + the second provider's rows (tests never build the app here)
publish_litellm()
ALLOWED_MODEL_IDS = allowed_model_ids()
MODEL_CAPABILITIES = model_capabilities()
MODEL_DEFAULT_MAX_TOKENS = model_default_max_tokens()
from app.schemas import model_catalog as _mc  # noqa: E402

_mc.reset()  # the `litellm` marker republishes per test


def test_catalog_is_exactly_the_registered_rows_in_registration_order():
    assert ALLOWED_MODEL_IDS[:N_GATEWAY] == GATEWAY_IDS
    assert all(m.startswith("litellm.") for m in ALLOWED_MODEL_IDS[N_GATEWAY:])
    assert set(ALLOWED_MODEL_IDS) == set(schema.model_catalog_table())
    assert set(schema.providers()) == {"modelgw", "litellm"}
    assert {row["kind"] for row in schema.providers().values()} == {"openai_compatible"}
    assert _mc.PROVIDER_KINDS == ("openai_compatible",)
    assert _mc.ROW_SOURCES == ("probed", "manual")
    assert MIN_MODEL_MAX_TOKENS == 256
    assert DEFAULT_RUNTIME_MAX_TOKENS >= MIN_MODEL_MAX_TOKENS
    assert MODEL_NOT_ALLOWED_CODE == "model.not_allowed"


def test_a_spec_without_a_model_gets_the_agent_default_role_and_no_model_knobs():
    spec = AgentSpec(**BASE)
    assert spec.model_id == DEFAULT_MODEL_ID  # the suite environment's `agent_default` role
    dumped = spec.model_dump()
    for knob in ("model_source", "model_region", "model_credential", "reasoning_effort"):
        assert knob not in dumped, knob


@pytest.mark.parametrize("field, value", [
    ("model_source", "legacy"), ("model_region", "us-east-1"),
    ("model_credential", "team-key"), ("reasoning_effort", "high"),
])
def test_a_stored_spec_may_carry_a_model_key_that_a_request_is_refused_for(field, value):
    """A stored spec that carries one of these keys keeps parsing (resume, list, redeploy
    read the stored spec); a NEW request naming one is refused by the request schema."""
    stored = AgentSpec(**{**BASE, field: value})
    assert field not in stored.model_dump()
    with pytest.raises(ValidationError) as exc:
        schema.AgentSpecRequest(**{**BASE, field: value})
    assert "extra_forbidden" in str(exc.value) or "Extra inputs" in str(exc.value)


@pytest.mark.empty_registry
def test_a_fresh_environment_has_no_model_and_says_where_to_register_one():
    """No provider registered: the catalog is empty, a spec is refused with the code and
    the page to go to — never "not allowed" for a model nobody picked, never a default
    pointing at a model that does not exist."""
    assert allowed_model_ids() == ()
    assert schema.providers() == {} and schema.model_catalog_entries() == []
    assert schema.active_embedding() is None
    for model_id in ("", "modelgw.glm-5.3"):
        with pytest.raises(schema.ModelRefusal) as exc:
            assert_model_allowed(model_id)
        assert exc.value.code == schema.MODEL_NONE_REGISTERED_CODE == "model.none_registered"
        assert schema.MODEL_PROVIDERS_PAGE in str(exc.value)
    with pytest.raises(ValidationError) as spec_exc:
        AgentSpec(**BASE)
    assert "model.none_registered" in str(spec_exc.value)


def test_no_model_named_and_no_default_chosen_is_its_own_refusal(unset_model_roles):
    """Models are registered but the `agent_default` role has none: say that, with the ids
    one could name and the tab where the default is chosen."""
    assert schema.agent_default_model_id() == ""
    with pytest.raises(schema.ModelRefusal) as exc:
        assert_model_allowed("")
    assert exc.value.code == schema.MODEL_DEFAULT_UNSET_CODE == "model.default_unset"
    assert "modelgw.glm-5.3" in str(exc.value) and "Model roles" in str(exc.value)
    with pytest.raises(ValidationError, match="model.default_unset"):
        AgentSpec(**BASE)
    assert AgentSpec(**BASE, model_id="modelgw.kimi-k3").model_id == "modelgw.kimi-k3"


@pytest.mark.parametrize("model_id", ALLOWED_MODEL_IDS)
def test_every_allowed_id_validates(model_id):
    assert AgentSpec(**BASE, model_id=model_id).model_id == model_id
    assert assert_model_allowed(model_id) == model_id


@pytest.mark.parametrize(
    "bad",
    [
        "global.anthropic.claude-sonnet-5",
        "glm-5.3",  # the upstream name without its provider prefix is not a catalog id
        "openai.gpt-5.6-sol",
        "arn:aws-cn:sagemaker:cn-northwest-1:111122223333:endpoint/x",
    ],
)
def test_any_other_model_id_is_refused_with_the_code(bad):
    with pytest.raises(ValidationError) as exc:
        AgentSpec(**BASE, model_id=bad)
    message = str(exc.value)
    assert MODEL_NOT_ALLOWED_CODE in message
    assert "modelgw.glm-5.3" in message and "modelgw.kimi-k3" in message


def test_capability_table_covers_the_whole_catalog_and_only_kimi_has_vision():
    assert set(MODEL_CAPABILITIES) == set(ALLOWED_MODEL_IDS)
    assert supports_native_images("modelgw.kimi-k3") is True
    assert supports_native_images("modelgw.glm-5.3") is False
    assert not any(supports_native_images(m) for m in ALLOWED_MODEL_IDS[2:])  # defaults
    # an id outside the catalog is conservatively non-vision, never a KeyError
    assert supports_native_images("unknown-model") is False


def test_capability_table_says_which_inference_params_each_model_accepts():
    """Kimi K3 rejects `temperature`, GLM 5.3
    accepts it — the one table answers every INFERENCE_PARAMS key for every catalog id."""
    assert INFERENCE_PARAMS == ("temperature",)
    for model_id in ALLOWED_MODEL_IDS:
        assert set(INFERENCE_PARAMS) <= set(MODEL_CAPABILITIES[model_id]), model_id
    assert inference_param_support("modelgw.kimi-k3") == {"temperature": False}
    assert inference_param_support("modelgw.glm-5.3") == {"temperature": True}
    config = {"max_tokens": 1024, "temperature": 0.0}
    assert supported_model_config("modelgw.kimi-k3", config) == {"max_tokens": 1024}
    assert supported_model_config("modelgw.glm-5.3", config) == config
    # an id outside the catalog is never pruned — the field is sent
    assert supported_model_config("unknown-model", config) == config
    assert inference_param_support("unknown-model") == {"temperature": True}


def test_default_max_tokens_is_model_aware_and_covers_the_whole_catalog():
    # GLM 5.3 / Kimi K3 need ≥ 16k once a skill is mounted — the row's
    # registered default; a model outside the catalog gets 4096.
    assert set(MODEL_DEFAULT_MAX_TOKENS) == set(ALLOWED_MODEL_IDS)
    for model_id in GATEWAY_IDS:
        assert default_runtime_max_tokens(model_id) == 16384
    for model_id in ALLOWED_MODEL_IDS[N_GATEWAY:]:  # a row registered without a ceiling: 8192
        assert default_runtime_max_tokens(model_id) == schema.DEFAULT_OPENAI_COMPATIBLE_MAX_TOKENS
    assert default_runtime_max_tokens("custom.byoc-model") == DEFAULT_RUNTIME_MAX_TOKENS == 4096
    assert DEFAULT_RUNTIME_MAX_TOKENS >= MIN_MODEL_MAX_TOKENS
    assert all(v <= schema.MAX_TOKENS_CEILING for v in MODEL_DEFAULT_MAX_TOKENS.values())


# ─── provider dimension ──────────────────────────────────────────────────────────


SF = "litellm.zai-org/GLM-5.3"


def test_providers_table_names_the_litellm_endpoint_credential_and_parameter():
    sf = schema.providers()["litellm"]
    assert sf["kind"] == "openai_compatible"
    assert sf["base_url"] == "https://api.litellm.example/v1"
    assert sf["credential_provider"] == "launchpad-litellm-t1"
    assert sf["ssm_parameter"] == "launchpad-litellm-t1-api-key"
    assert sf["api_key_env"] == "LAUNCHPAD_LITELLM_API_KEY"
    assert sf["id_prefix"] == "litellm."
    gateway = schema.providers()["modelgw"]
    assert gateway["kind"] == "openai_compatible"
    assert gateway["base_url"] == "https://model-gateway.example/v1"
    assert gateway["credential_provider"] == "launchpad-modelgw-t1"
    assert gateway["ssm_parameter"] == "launchpad-modelgw-t1-api-key"
    # no row carries a region, a "required" lock or a built-in flag
    for row in schema.providers().values():
        assert not {"required", "builtin", "model_region", "credential_source"} & set(row)
    assert all(row["credential_provider"].startswith("launchpad-")
               for row in schema.providers().values())


def test_registered_litellm_rows_resolve_to_the_provider():
    defaults = [name for name, _ in schema.parse_provider_models(LITELLM_MODELS)]
    # the catalog's OpenAI-compatible defaults (max 8192 / judge 4096) are sane for these
    # reasoning models
    assert defaults == ["zai-org/GLM-5.3", "deepseek-ai/DeepSeek-V4-Pro", "Qwen/Qwen3.8-27B",
                        "Pro/moonshotai/Kimi-K2.6"]
    for name in defaults:
        model_id = f"litellm.{name}"
        assert model_id in ALLOWED_MODEL_IDS
        entry = schema.model_entry(model_id)
        assert entry["provider"] == "litellm" and entry["kind"] == "openai_compatible"
        assert entry["base_url"] == "https://api.litellm.example/v1"
        assert entry["credential_provider"] == "launchpad-litellm-t1"
        assert entry["api_model_name"] == name == schema.api_model_name(model_id)
        assert schema.supports_tools(model_id) and entry["streaming"]
        assert schema.model_provider(model_id) is schema.providers()["litellm"]
    assert schema.model_provider("modelgw.glm-5.3") is schema.providers()["modelgw"]
    # an id outside the catalog has no provider — nothing stands in for it
    with pytest.raises(KeyError):
        schema.model_provider("custom.byoc")
    assert schema.api_model_name("modelgw.glm-5.3") == "glm-5.3"


def test_every_catalog_row_answers_the_provider_traits():
    for model_id in ALLOWED_MODEL_IDS:
        entry = schema.model_entry(model_id)
        for key in ("provider", "kind", "label", "api_model_name", "base_url",
                    "credential_provider", "vision", "temperature", "tools", "streaming",
                    "default_max_tokens", "default_judge_max_tokens"):
            assert key in entry, (model_id, key)
        assert entry["provider"] in schema.providers()
        assert entry["kind"] == schema.providers()[entry["provider"]]["kind"]
        assert set(INFERENCE_PARAMS) <= set(MODEL_CAPABILITIES[model_id])
        assert {"tools", "streaming"} <= set(MODEL_CAPABILITIES[model_id])
    table = schema.model_provider_table()
    assert set(table) == set(ALLOWED_MODEL_IDS)
    assert table["modelgw.glm-5.3"]["base_url"] == "https://model-gateway.example/v1"
    assert table[SF]["base_url"] == "https://api.litellm.example/v1"
    assert table[SF]["credential_provider"] == "launchpad-litellm-t1"


def test_override_grammar_builds_catalogs_and_refuses_typos():
    spec = ("Qwen/Qwen3-8B:notools+max=4096+judge=2048, zai-org/GLM-4.5V:vision , "
            "deepseek-ai/DeepSeek-V3")
    with pytest.raises(TypeError):  # every row belongs to a provider row: none is built in
        schema.build_model_catalog(spec)
    catalog = schema.build_model_catalog(spec, LITELLM_PROVIDER)
    assert list(catalog) == ["litellm.Qwen/Qwen3-8B", "litellm.zai-org/GLM-4.5V",
                             "litellm.deepseek-ai/DeepSeek-V3"]
    small = catalog["litellm.Qwen/Qwen3-8B"]
    assert small["tools"] is False and small["default_max_tokens"] == 4096
    assert small["default_judge_max_tokens"] == 2048 and small["vision"] is False
    vision = catalog["litellm.zai-org/GLM-4.5V"]
    assert vision["vision"] is True and vision["tools"] is True and vision["streaming"] is True
    plain = catalog["litellm.deepseek-ai/DeepSeek-V3"]
    assert plain["default_max_tokens"] == schema.DEFAULT_OPENAI_COMPATIBLE_MAX_TOKENS
    assert plain["label"] == "DeepSeek-V3 (LiteLLM)"
    assert schema.build_model_catalog("", LITELLM_PROVIDER) == {}  # an empty spec: no row
    notemp = schema.build_model_catalog("kimi-k3:notemp", LITELLM_PROVIDER)["litellm.kimi-k3"]
    assert notemp["temperature"] is False and small["temperature"] is True
    for bad in ("Qwen/Qwen3-8B:turbo", "Qwen/Qwen3-8B:max=12", "Qwen/Qwen3-8B:max=abc", ":tools",
                "Qwen/Qwen 3"):
        with pytest.raises(ValueError, match="model catalog override"):
            schema.parse_provider_models(bad)


def test_litellm_model_is_an_agent_model_when_it_has_tools_and_judge_only_otherwise(
    monkeypatch,
):
    spec = AgentSpec(**BASE, model_id=SF)
    assert spec.model_id == SF
    # a judge-only row: allowed in the catalog, refused as an agent model with its own code
    judge_only = "litellm.Qwen/Qwen3-8B"
    # publish the row into the snapshot (no module constant to overlay)
    from app.schemas import model_catalog

    entry = schema.openai_compatible_entry("litellm", "Qwen/Qwen3-8B", {"tools": False},
                                           LITELLM_PROVIDER)
    model_catalog.publish(model_catalog.extended(
        model_catalog.current(),
        models={judge_only: model_catalog.model_row_from_legacy(entry, source="manual")}))
    assert schema.model_capabilities()[judge_only]["tools"] is False
    assert assert_model_allowed(judge_only) == judge_only  # judges go through this one
    with pytest.raises(ValueError, match=schema.MODEL_TOOLS_UNSUPPORTED_CODE):
        schema.assert_agent_model_allowed(judge_only)
    with pytest.raises(ValidationError) as exc:
        AgentSpec(**BASE, model_id=judge_only)
    assert "model.tools_unsupported" in str(exc.value) and "tool calling" in str(exc.value)
    with pytest.raises(ValidationError, match="model.tools_unsupported"):
        AgentSpec(**{**BASE, "method": "byoc", "system_prompt": ""},
                  byoc={"artifact_kind": "code_zip", "upload_id": "u1",
                        "allowed_models": [judge_only]})


def test_byoc_may_carry_models_of_several_providers():
    spec = AgentSpec(**{**BASE, "method": "byoc", "system_prompt": ""},
                     byoc={"artifact_kind": "code_zip", "upload_id": "u1",
                           "allowed_models": [SF, "modelgw.glm-5.3"]})
    assert spec.allowed_model_ids == [SF, "modelgw.glm-5.3"]


def test_catalog_entries_carry_the_provider():
    entries = {e["model_id"]: e for e in schema.model_catalog_entries()}
    assert entries[SF]["provider"] == "litellm"
    assert entries[SF]["provider_label"] == "LiteLLM"
    assert entries[SF]["provider_kind"] == "openai_compatible" and entries[SF]["tools"] is True
    assert entries[SF]["api_model_name"] == "zai-org/GLM-5.3"
    assert entries["modelgw.glm-5.3"]["provider_kind"] == "openai_compatible"
    assert entries["modelgw.glm-5.3"]["provider_label"] == "Model Gateway"


# ─── a model whose provider has no key is marked and refused at selection ───────────────
SF_ENV = "LAUNCHPAD_LITELLM_API_KEY"


@pytest.fixture
def sf_unconfigured(monkeypatch):
    """No hub key (the hermetic default; made explicit) — and no workspace map passed."""
    monkeypatch.delenv(SF_ENV, raising=False)


def test_provider_configured_prefers_the_bootstrap_record_over_the_hub_env(sf_unconfigured,
                                                                             monkeypatch):
    assert schema.provider_configured("modelgw") is True  # the suite exports its key
    assert schema.provider_configured("litellm") is False
    # the hub env alone (a yaml with no record) configures it
    monkeypatch.setenv(SF_ENV, "k")
    assert schema.provider_configured("litellm") is True
    # the bootstrap's record wins both ways: it says whether the Identity provider exists
    record = {"model_credentials": {"litellm": {"configured": False}}}
    assert schema.provider_configured("litellm", record) is False
    monkeypatch.delenv(SF_ENV)
    record["model_credentials"]["litellm"]["configured"] = True
    assert schema.provider_configured("litellm", record) is True
    # no map (None) = the hub's own environment — never a Settings read (workspace funnel)
    assert schema.configured_providers() == {"modelgw": True, "litellm": False}
    # a workspace map answers for the providers it records; the others read the hub's env
    assert schema.configured_providers(record)["litellm"] is True
    assert schema.model_available(SF, record) and schema.model_available("modelgw.glm-5.3")
    assert schema.model_available(SF) is False
    assert schema.model_available("legacy.custom") is True  # the catalog check refuses it


def test_unconfigured_provider_model_is_refused_with_the_code_and_the_ssm_parameter(
    sf_unconfigured,
):
    with pytest.raises(schema.ModelRefusal) as exc:
        schema.assert_model_available(SF, "judge model_id")
    assert exc.value.code == schema.MODEL_PROVIDER_UNCONFIGURED_CODE
    assert exc.value.code == "model.provider_unconfigured"
    message = str(exc.value)
    assert message.startswith("model.provider_unconfigured: judge model_id ")
    assert "LiteLLM" in message and "launchpad-litellm-t1-api-key" in message
    assert SF_ENV in message and "make bootstrap" in message
    assert schema.model_refusal_code(exc.value) == "model.provider_unconfigured"
    with pytest.raises(schema.ModelRefusal) as exc2:
        schema.assert_agent_model_available(SF)
    assert exc2.value.code == "model.provider_unconfigured"
    # the catalog refusal keeps its code and message, and a plain ValueError maps to it
    with pytest.raises(schema.ModelRefusal) as exc3:
        schema.assert_model_available("global.anthropic.claude-opus-5")
    assert exc3.value.code == MODEL_NOT_ALLOWED_CODE
    assert schema.model_refusal_code(ValueError("x")) == MODEL_NOT_ALLOWED_CODE
    # a model of a configured provider passes
    assert schema.assert_model_available("modelgw.glm-5.3") == "modelgw.glm-5.3"
    assert schema.assert_agent_model_available("modelgw.kimi-k3")


def test_unconfigured_provider_model_passes_once_the_key_is_configured(sf_unconfigured,
                                                                        monkeypatch):
    monkeypatch.setenv(SF_ENV, "k")
    assert schema.assert_model_available(SF) == SF
    assert schema.assert_agent_model_available(SF) == SF
    record = {"model_credentials": {"litellm": {"configured": True}}}
    monkeypatch.delenv(SF_ENV)
    assert schema.assert_model_available(SF, resources=record) == SF


def test_agent_spec_still_parses_an_unconfigured_provider_model_but_the_guard_refuses_it(
    sf_unconfigured,
):
    """Stored specs (pipeline resume, canary, optimization) must keep parsing when a
    provider's key is rotated away — the refusal is the request-boundary guard's."""
    spec = AgentSpec(**BASE, model_id=SF)
    assert spec.model_id == SF
    with pytest.raises(schema.ModelRefusal) as exc:
        schema.assert_spec_models_available(spec)
    assert exc.value.code == "model.provider_unconfigured" and "model_id" in str(exc.value)
    byoc = AgentSpec(name="byoc-probe", method="byoc", system_prompt="p",
                     model_id="modelgw.glm-5.3",
                     byoc={"artifact_kind": "code_zip", "upload_id": "u1",
                           "allowed_models": ["modelgw.glm-5.3", SF]})
    with pytest.raises(schema.ModelRefusal) as exc2:
        schema.assert_spec_models_available(byoc)
    assert "byoc.allowed_models entry" in str(exc2.value)
    # a workspace whose record says configured passes the same spec
    record = {"model_credentials": {"litellm": {"configured": True}}}
    schema.assert_spec_models_available(spec, record)
    schema.assert_spec_models_available(byoc, record)
    schema.assert_spec_models_available(AgentSpec(**BASE))  # the default: configured


def test_catalog_entries_mark_an_unconfigured_provider_model(sf_unconfigured, monkeypatch):
    entries = {e["model_id"]: e for e in schema.model_catalog_entries()}
    assert entries["modelgw.glm-5.3"]["available"] is True
    assert entries[SF]["available"] is False
    # configured (env or record) → available
    monkeypatch.setenv(SF_ENV, "k")
    assert {e["model_id"]: e["available"] for e in schema.model_catalog_entries()}[SF] is True
    monkeypatch.delenv(SF_ENV)
    record = {"model_credentials": {"litellm": {"configured": True}}}
    assert {e["model_id"]: e["available"]
            for e in schema.model_catalog_entries(record)}[SF] is True
