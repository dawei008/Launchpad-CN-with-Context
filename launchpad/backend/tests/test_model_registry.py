"""`services/model_registry.py` + the snapshot holder: the empty start, CRUD, journal versions,
refresh / stamp invalidation, the function views, enable flags, referrers, no secret at rest."""

import json

import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError, NotFoundError
from app.models.ledger import Agent
from app.models.model_registry import (
    Model,
    ModelCatalogChange,
    ModelProvider,
    WorkspaceModelSetting,
)
from app.schemas import agent as schema
from app.schemas import model_catalog
from app.schemas.agent import AgentSpec
from app.services import model_registry
from tests import model_fixtures

BASE = {"name": "registry-probe", "method": "zip_runtime", "system_prompt": "p"}
SF = "litellm.zai-org/GLM-5.3"
SF_ENV = "LAUNCHPAD_LITELLM_API_KEY"
SF_RECORD = {"model_credentials": {"litellm": {"configured": True}}}
ACME_URL = "https://api.litellm.example/acme/v1"  # on the default host allowlist


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.delenv(SF_ENV, raising=False)
    monkeypatch.delenv("LAUNCHPAD_ACME_API_KEY", raising=False)
    # the holder may carry state from an earlier create_app() in this worker;
    # reset BEFORE the body so every test starts from the suite's catalog (order-independent)
    model_catalog.reset()
    yield
    model_registry.set_probe_hooks(None)
    model_registry.set_embedding_guard(None)
    model_catalog.reset()


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def seeded(db):
    return model_fixtures.seed_suite_catalog(db)


@pytest.fixture
def empty_registry(db):
    """The shared per-process temp ledger may already carry the rows an earlier
    `create_app()` inserted (conftest's `clean_tables` wipes AFTER each
    test, so the first test of a worker sees them). Empty the four registry tables before
    the body so the test means the same alone and under xdist."""
    for table in (WorkspaceModelSetting, ModelCatalogChange, Model, ModelProvider):
        db.query(table).delete()
    db.commit()
    model_catalog.reset()
    yield db


def _acme(db, **extra) -> ModelProvider:
    return model_registry.create_provider(db, {
        "name": "acme", "kind": "openai_compatible", "label": "Acme", "base_url": ACME_URL,
        **extra}, actor="op")


def _acme_model(db, provider, name="acme-org/Foo-7B", **extra) -> Model:
    return model_registry.create_model(db, provider, {"api_model_name": name, "kind": "chat",
                                                      **extra}, actor="op")


# ── nothing is built in ───────────────────────────────────────────────────────────────
@pytest.mark.empty_registry
def test_an_empty_ledger_is_an_empty_catalog_and_a_start_inserts_nothing(empty_registry):
    """A fresh environment: no provider, no model, no journal row — and the start-up publish
    (`publish_from_ledger`) writes none. The page is empty until an administrator registers
    the model gateway."""
    from tests import conftest

    db = empty_registry
    assert db.query(Model).count() == 0 and db.query(ModelCatalogChange).count() == 0
    catalog = conftest.REAL_LOAD_CATALOG(db)
    assert catalog.providers == {} and catalog.models == {} and catalog.version == 0
    assert model_registry.stamp(db) == 0
    published = conftest.REAL_PUBLISH_FROM_LEDGER(db)
    assert published is model_catalog.current() and published.allowed_ids() == ()
    assert published.embedding_model() is None and published.default_chat_model() is None
    assert db.query(ModelProvider).count() == 0 and db.query(Model).count() == 0
    assert model_registry.list_changes(db) == []


@pytest.mark.empty_registry
def test_the_first_provider_and_model_an_administrator_registers_are_all_there_is(
        empty_registry):
    db = empty_registry
    provider = _acme(db)
    assert set(model_catalog.current().providers) == {"acme"}
    assert model_catalog.current().allowed_ids() == ()  # a provider alone serves nothing
    row = _acme_model(db, provider)
    snapshot = model_catalog.current()
    assert snapshot.allowed_ids() == (row.model_id,) == ("acme.acme-org/Foo-7B",)
    # nothing made it the default: the administrator chooses the roles
    assert snapshot.default_chat_model() is None and not row.is_default
    assert [c.operation for c in model_registry.list_changes(db)] == [
        "model.create", "provider.create"]
    # the table has no column that would mark or serve a built-in provider
    columns = {c.name for c in ModelProvider.__table__.columns}
    assert not {"builtin", "required", "credential_source", "model_region"} & columns


def test_the_suite_runs_on_a_registered_gateway_not_on_a_product_seed(db):
    """The hermetic suite's own stand-in (`tests/model_fixtures.py`): one OpenAI-compatible
    provider with four chat rows and the active embedding row, written like an
    administrator's rows."""
    first = model_fixtures.seed_suite_catalog(db)
    assert first is model_catalog.current() and first.version >= 1
    assert db.query(ModelProvider).count() == 1 and db.query(Model).count() == 5
    gateway = db.query(ModelProvider).filter_by(name="modelgw").one()
    assert gateway.kind == "openai_compatible" and gateway.id_prefix == "modelgw."
    assert gateway.credential_ssm_parameter == "launchpad-modelgw-t1-api-key"
    assert {m.model_id for m in db.query(Model)} == {
        "modelgw.glm-5.3", "modelgw.kimi-k3", "modelgw.glm-5", "modelgw.kimi-k2.5",
        "modelgw.amazon.titan-embed-text-v2:0"}
    assert {row.source for row in db.query(Model)} == {"manual"}
    second = model_fixtures.seed_suite_catalog(db)
    assert second.version == first.version and db.query(Model).count() == 5


def test_an_admin_registers_litellm_with_an_ssm_parameter_name(db, seeded):
    """An administrator adds an OpenAI-compatible provider through the registry API with the
    SSM parameter NAME of its key (never the key); its rows get the derived ids, names and
    credential names."""
    from tests import model_fixtures

    assert "litellm" not in model_catalog.current().providers
    provider = model_fixtures.register_litellm(db)
    assert provider.enabled
    assert provider.kind == "openai_compatible" and provider.id_prefix == "litellm."
    assert provider.credential_ssm_parameter == "launchpad-litellm-t1-api-key"
    assert provider.credential_provider == "launchpad-litellm-t1"
    assert provider.credential_env == "LAUNCHPAD_LITELLM_API_KEY"
    snapshot = model_catalog.current()
    assert snapshot.version > seeded.version
    assert [m for m in snapshot.allowed_ids() if m.startswith("litellm.")] == [
        SF, "litellm.deepseek-ai/DeepSeek-V4-Pro", "litellm.Qwen/Qwen3.8-27B",
        "litellm.Pro/moonshotai/Kimi-K2.6"]
    row = snapshot.models[SF]
    assert row.source == "manual" and row.label == "GLM-5.3 (LiteLLM)" and row.tools
    assert row.default_max_tokens == 8192 and row.default_judge_max_tokens == 4096
    assert schema.providers()["litellm"] == {
        "kind": "openai_compatible", "label": "LiteLLM",
        "base_url": "https://api.litellm.example/v1",
        "credential_provider": "launchpad-litellm-t1",
        "ssm_parameter": "launchpad-litellm-t1-api-key",
        "api_key_env": "LAUNCHPAD_LITELLM_API_KEY", "id_prefix": "litellm."}
    # unconfigured until the parameter exists — the key is never part of the registry
    assert schema.configured_providers() == {"modelgw": True, "litellm": False}
    assert schema.configured_providers(SF_RECORD)["litellm"] is True
    # the journal recorded the admin's writes, not a seed
    ops = [c.operation for c in model_registry.list_changes(db, limit=10)]
    assert ops[:5] == ["model.create"] * 4 + ["provider.create"]


# ── providers ────────────────────────────────────────────────────────────────────────
def test_create_provider_derives_names_and_bumps_the_version(db, seeded):
    row = _acme(db)
    assert row.id.startswith("mp_") and row.credential_provider == "launchpad-acme-t1"
    assert row.credential_ssm_parameter == "launchpad-acme-t1-api-key"
    assert row.credential_env == "LAUNCHPAD_ACME_API_KEY"
    assert row.id_prefix == "acme." and row.enabled
    assert row.base_url == ACME_URL
    snapshot = model_catalog.current()
    assert snapshot.version == seeded.version + 1 == model_registry.stamp(db)
    assert "acme" in snapshot.providers and "acme" in schema.providers()
    assert schema.providers()["acme"] == {
        "kind": "openai_compatible", "label": "Acme", "base_url": ACME_URL,
        "credential_provider": "launchpad-acme-t1", "ssm_parameter": "launchpad-acme-t1-api-key",
        "api_key_env": "LAUNCHPAD_ACME_API_KEY", "id_prefix": "acme."}
    assert schema.configured_providers() == {"modelgw": True, "acme": False}
    change = model_registry.list_changes(db)[0]
    assert change.operation == "provider.create" and change.target_id == row.id
    assert change.before is None and change.after["name"] == "acme" and change.actor == "op"


@pytest.mark.parametrize("data, code", [
    ({"base_url": "http://api.litellm.example/v1"}, "model_provider.invalid_base_url"),
    ({"base_url": "https://user:pw@api.litellm.example/v1"}, "model_provider.invalid_base_url"),
    ({"base_url": "https://10.0.0.8/v1"}, "model_provider.invalid_base_url"),
    ({"base_url": "https://169.254.169.254/latest"}, "model_provider.invalid_base_url"),
    ({"base_url": None}, "model_provider.invalid_base_url"),
    ({"credential_ssm_parameter": "my-key"}, "model_provider.invalid_ssm_parameter"),
    ({"name": "Acme"}, "model_provider.invalid_name"),
    ({"kind": "anthropic"}, "model_provider.invalid_kind"),
])
def test_create_provider_refuses_bad_input_before_writing(db, seeded, data, code):
    version = model_registry.stamp(db)
    with pytest.raises(AppError) as exc:
        _acme(db, **data)
    assert exc.value.code == code and exc.value.status_code == 422
    assert model_registry.stamp(db) == version and db.query(ModelProvider).count() == 1


def test_host_allowlist_follows_the_operator_setting_and_wildcards():
    """The operator allowlist is not a
    precondition — an EMPTY list (the default) lets any public https host through; a
    NON-EMPTY list is lock mode and still restricts (exact or `*.suffix`); the denylist is
    checked always. The SSRF half (IP literal, private resolution) holds whatever the lists say."""
    assert get_settings().model_provider_allowed_hosts == []
    assert get_settings().model_provider_denied_hosts == []
    # default: any public https host, with or without a trailing slash
    assert model_registry.validate_base_url("https://api.litellm.example/v1/", "openai_compatible"
                                            ) == "https://api.litellm.example/v1"
    assert model_registry.validate_base_url("https://api.ppinfra.com/v3/openai",
                                            "openai_compatible") == "https://api.ppinfra.com/v3/openai"
    assert model_registry.validate_base_url("https://api.acme.example/v1", "openai_compatible")
    # lock mode: a non-empty allowlist restricts (exact + wildcard)
    assert model_registry.validate_base_url("https://api.acme.example/v1", "openai_compatible",
                                            ["api.acme.example"])
    assert model_registry.validate_base_url("https://cn.litellm.example/x", "openai_compatible",
                                            ["*.litellm.example"])
    with pytest.raises(AppError) as exc:
        model_registry.validate_base_url("https://api.acme.example/v1", "openai_compatible",
                                         ["*.other.example"])
    assert exc.value.code == "model_provider.host_not_allowed"
    assert exc.value.detail["setting"] == "model_provider_allowed_hosts"
    assert exc.value.detail["mode"] == "lock" and "lock mode" in exc.value.message
    # denylist: refused whatever the allowlist says, exact or wildcard
    for denied in (["api.acme.example"], ["*.acme.example"]):
        with pytest.raises(AppError) as exc:
            model_registry.validate_base_url("https://api.acme.example/v1", "openai_compatible",
                                             ["api.acme.example"], denied)
        assert exc.value.code == "model_provider.host_not_allowed"
        assert exc.value.detail["setting"] == "model_provider_denied_hosts"
        assert exc.value.detail["mode"] == "deny"
    # the SSRF half still holds without any list
    for bad in ("https://10.0.0.8/v1", "https://[::1]/v1", "http://api.acme.example/v1"):
        with pytest.raises(AppError) as exc:
            model_registry.validate_base_url(bad, "openai_compatible")
        assert exc.value.code == "model_provider.invalid_base_url", bad
    # every provider is an endpoint: there is no kind without a base URL
    with pytest.raises(AppError) as exc:
        model_registry.validate_base_url(None, "openai_compatible")
    assert exc.value.code == "model_provider.invalid_base_url"


def test_host_lists_are_read_from_settings_when_not_passed(monkeypatch):
    """The Settings fields drive the default call (the routers pass nothing)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "model_provider_allowed_hosts", ["*.litellm.example"])
    assert model_registry.validate_base_url("https://api.litellm.example/v1", "openai_compatible")
    with pytest.raises(AppError) as exc:
        model_registry.validate_base_url("https://api.ppinfra.com/v3", "openai_compatible")
    assert exc.value.detail == {"host": "api.ppinfra.com", "mode": "lock",
                                "setting": "model_provider_allowed_hosts",
                                "allowed": ["*.litellm.example"]}
    monkeypatch.setattr(settings, "model_provider_allowed_hosts", [])
    monkeypatch.setattr(settings, "model_provider_denied_hosts", ["api.ppinfra.com"])
    with pytest.raises(AppError) as exc:
        model_registry.validate_base_url("https://api.ppinfra.com/v3", "openai_compatible")
    assert exc.value.detail["setting"] == "model_provider_denied_hosts"
    assert model_registry.validate_base_url("https://api.acme.example/v1", "openai_compatible")


def test_update_and_delete_provider(db, seeded):
    row = _acme(db)
    model_registry.update_provider(
        db, row, {"label": "Acme Cloud", "enabled": False,
                  "credential_ssm_parameter": "launchpad-acme2-t1-api-key"}, "op2")
    assert row.label == "Acme Cloud" and not row.enabled
    assert row.credential_ssm_parameter == "launchpad-acme2-t1-api-key" and row.updated_by == "op2"
    assert schema.providers()["acme"]["ssm_parameter"] == "launchpad-acme2-t1-api-key"
    # a public host is accepted without an allowlist; the SSRF half still refuses
    model_registry.update_provider(db, row, {"base_url": "https://api.example.com/"}, "op")
    assert row.base_url == "https://api.example.com"
    with pytest.raises(AppError) as exc:
        model_registry.update_provider(db, row, {"base_url": "https://10.0.0.8/v1"}, "op")
    assert exc.value.code == "model_provider.invalid_base_url"
    model = _acme_model(db, row)
    assert model.model_id in schema.model_catalog_table()
    model_registry.delete_provider(db, row, "op")
    assert "acme" not in model_catalog.current().providers
    assert model.model_id not in schema.model_catalog_table() and db.query(Model).count() == 5
    ops = [c.operation for c in model_registry.list_changes(db)]
    assert ops[:5] == ["provider.delete", "model.create", "provider.update", "provider.update",
                       "provider.create"]
    with pytest.raises(NotFoundError):
        model_registry.get_provider(db, row.id)


# ── models ───────────────────────────────────────────────────────────────────────────
def test_create_model_without_probe_uses_kind_defaults_as_manual(db, seeded):
    acme = _acme(db)
    row = _acme_model(db, acme)
    assert row.id.startswith("md_") and row.model_id == "acme.acme-org/Foo-7B"
    assert row.label == "Foo-7B (Acme)" and row.kind == "chat" and row.enabled
    assert row.tools and row.streaming and not row.vision
    assert row.inference_params == {"temperature": True, "top_p": True}
    assert row.default_max_tokens == 8192 and row.default_judge_max_tokens == 4096
    assert row.source == "manual" and set(row.capability_sources.values()) == {"manual"}
    assert row.sort_order > 2 and not row.is_default  # after the three seeded rows
    # visible to every legacy view, in picker order (appended)
    assert list(schema.allowed_model_ids())[-1] == row.model_id
    entry = schema.model_catalog_table()[row.model_id]
    assert entry["provider"] == "acme" and entry["kind"] == "openai_compatible"
    assert entry["base_url"] == ACME_URL and entry["credential_provider"] == "launchpad-acme-t1"
    assert tuple(entry) == model_catalog.LEGACY_MODEL_KEYS
    assert schema.model_capabilities()[row.model_id]["tools"] is True
    assert schema.model_default_max_tokens()[row.model_id] == 8192
    assert schema.model_provider_table()[row.model_id]["api_model_name"] == "acme-org/Foo-7B"
    assert schema.judge_budget_defaults()[row.model_id] == 4096
    assert schema.api_model_name(row.model_id) == "acme-org/Foo-7B"
    assert schema.model_entry(row.model_id)["kind"] == "openai_compatible"
    assert schema.model_provider(row.model_id) is schema.providers()["acme"]
    assert schema.api_model_name(row.model_id) == "acme-org/Foo-7B"
    entries = {e["model_id"]: e for e in schema.model_catalog_entries()}
    assert entries[row.model_id]["source"] == "manual" and entries[row.model_id]["kind"] == "chat"
    assert entries[row.model_id]["available"] is False  # no key for acme anywhere
    assert schema.assert_model_allowed(row.model_id) == row.model_id
    assert AgentSpec(**BASE, model_id=row.model_id).model_id == row.model_id
    with pytest.raises(schema.ModelRefusal) as exc:
        schema.assert_model_available(row.model_id)
    assert exc.value.code == "model.provider_unconfigured" and "launchpad-acme-t1-api-key" in str(
        exc.value)
    assert schema.model_descriptor(row.model_id) == {
        "model_id": row.model_id, "kind": "openai_compatible", "model_kind": "chat",
        "base_url": ACME_URL, "api_model_name": "acme-org/Foo-7B",
        "credential_provider": "launchpad-acme-t1", "streaming": True,
        "inference_params": {"temperature": True, "top_p": True}, "judge_max_tokens": 4096,
        "default_max_tokens": 8192, "max_output_tokens": None,
        "catalog_version": model_catalog.current().version,
        # additive: the registry provider name; embedding rows also carry `embedding`
        "provider": "acme",
    }


def test_create_model_with_probed_findings_and_overrides_records_sources(db, seeded):
    acme = _acme(db)
    probed = _acme_model(db, acme, name="acme-org/Probed",
                         probe_record={"checked_at": "2026-10-14T10:00:00+00:00",
                                       "latency_ms": 120, "findings": {"tools": True},
                                       "errors": {}, "raw_hint": {}})
    assert probed.source == "manual"  # nothing probed: kind defaults
    row = model_registry.create_model(db, acme, {
        "api_model_name": "acme-org/Bar", "kind": "chat",
        "probe_record": {"checked_at": "x", "latency_ms": 1, "findings": {}, "errors": {},
                         "raw_hint": {}},
    }, "op", probed={"tools": False, "temperature": False, "streaming": True, "exists": True})
    assert row.source == "probed" and not row.tools
    assert row.inference_params == {"temperature": False, "top_p": True}
    assert row.capability_sources["tools"] == "probed"
    assert row.capability_sources["temperature"] == "probed"
    assert row.capability_sources["streaming"] == "probed"
    assert row.capability_sources["vision"] == "manual" and row.probe["latency_ms"] == 1
    # a judge-only row: catalog member, refused as an agent model, accepted as a judge
    assert schema.assert_model_allowed(row.model_id) == row.model_id
    with pytest.raises(schema.ModelRefusal, match="model.tools_unsupported"):
        schema.assert_agent_model_allowed(row.model_id)
    assert schema.inference_param_support(row.model_id) == {"temperature": False}
    assert schema.supported_model_config(row.model_id, {"max_tokens": 1, "temperature": 0.1}
                                         ) == {"max_tokens": 1}
    # overrides win over probed values and mark the row manual
    manual = model_registry.create_model(db, acme, {
        "api_model_name": "acme-org/Baz", "kind": "chat",
        "overrides": {"tools": True, "vision": True, "inference_params": {"top_p": False},
                      "default_max_tokens": 32768, "max_output_tokens": 65536},
    }, "op", probed={"tools": False})
    assert manual.source == "manual" and manual.tools and manual.vision
    assert manual.capability_sources["tools"] == "manual"
    assert manual.inference_params == {"temperature": True, "top_p": False}
    assert manual.default_max_tokens == 32768 and manual.max_output_tokens == 65536
    assert schema.model_max_output_tokens(manual.model_id) == 65536
    assert schema.supports_native_images(manual.model_id) is True
    with pytest.raises(AppError) as exc:
        _acme_model(db, acme, name="acme-org/Bar")
    assert exc.value.code == "model.exists" and exc.value.status_code == 409
    with pytest.raises(AppError) as exc:
        _acme_model(db, acme, name="acme-org/Emb", kind="embedding")
    assert exc.value.code == "model.invalid" and "embedding_dimension" in exc.value.message
    emb = _acme_model(db, acme, name="acme-org/Emb", kind="embedding",
                      overrides={"embedding_dimension": 768})
    assert emb.kind == "embedding" and emb.embedding_dimension == 768 and not emb.is_default
    assert emb.model_id not in schema.allowed_model_ids()  # embedding rows are never chat rows
    assert model_catalog.current().embedding_model().model_id == (
        "modelgw.amazon.titan-embed-text-v2:0")


@pytest.mark.litellm(registry=True)
def test_update_model_flips_sources_and_guards_the_default(db, seeded):
    sf = model_registry.get_provider(db, "litellm")
    row = model_registry.get_model(db, sf, SF)
    assert row.source == "manual"  # an admin-registered row, not a seeded one
    model_registry.update_model(db, sf, row, {"tools": False, "label": "GLM via SF"}, "op")
    assert row.source == "manual" and row.capability_sources["tools"] == "manual"
    assert row.capability_sources["vision"] == "manual" and row.label == "GLM via SF"
    assert schema.model_capabilities()[SF]["tools"] is False
    assert schema.model_catalog_table()[SF]["label"] == "GLM via SF"
    # by Launchpad id with a slash, and by row id
    assert model_registry.get_model(db, sf, row.id) is row
    gateway = model_registry.get_provider(db, "modelgw")
    glm = model_registry.get_model(db, gateway, "modelgw.glm-5.3")
    kimi = model_registry.get_model(db, gateway, "modelgw.kimi-k3")
    assert glm.is_default and not kimi.is_default
    with pytest.raises(AppError) as exc:
        model_registry.update_model(db, gateway, glm, {"enabled": False}, "op")
    assert exc.value.code == "model.is_default" and exc.value.status_code == 409
    with pytest.raises(AppError) as exc:
        model_registry.update_model(db, gateway, glm, {"is_default": False}, "op")
    assert exc.value.code == "model.is_default"
    with pytest.raises(AppError) as exc:  # default chat model needs a configured provider
        model_registry.update_model(db, sf, row, {"is_default": True}, "op")
    assert exc.value.code == "model.default_invalid" and exc.value.status_code == 422
    model_registry.update_model(db, gateway, kimi, {"is_default": True}, "op")
    db.refresh(glm)
    assert kimi.is_default and not glm.is_default
    entries = {e["model_id"]: e["default"] for e in schema.model_catalog_entries()}
    assert entries["modelgw.kimi-k3"] is True and entries["modelgw.glm-5.3"] is False
    assert model_catalog.current().default_chat_model().model_id == "modelgw.kimi-k3"
    # judge-only rows cannot be the default chat model
    model_registry.update_model(db, gateway, glm, {"tools": False}, "op")
    with pytest.raises(AppError) as exc:
        model_registry.update_model(db, gateway, glm, {"is_default": True}, "op")
    assert exc.value.code == "model.default_invalid"


@pytest.mark.litellm(registry=True)
def test_disabled_model_is_hidden_from_pickers_but_stored_specs_parse(db, seeded):
    sf = model_registry.get_provider(db, "litellm")
    row = model_registry.get_model(db, sf, SF)
    model_registry.update_model(db, sf, row, {"enabled": False}, "op")
    assert not model_catalog.current().model_enabled(SF)
    assert SF not in {e["model_id"] for e in schema.model_catalog_entries(SF_RECORD)}
    # stored specs parse
    assert SF in schema.allowed_model_ids() and SF in schema.model_catalog_table()
    spec = AgentSpec(**BASE, model_id=SF)
    assert spec.model_id == SF
    assert schema.model_available(SF, SF_RECORD) is False
    with pytest.raises(schema.ModelRefusal) as exc:
        schema.assert_spec_models_available(spec, SF_RECORD)
    assert exc.value.code == "model.not_allowed" and "disabled in the model registry" in str(
        exc.value)
    with pytest.raises(schema.ModelRefusal):
        schema.assert_agent_model_available(SF, resources=SF_RECORD)
    model_registry.update_model(db, sf, row, {"enabled": True}, "op")
    assert schema.assert_spec_models_available(spec, SF_RECORD) is None


@pytest.mark.litellm(registry=True)
def test_workspace_flags_scope_availability_to_one_workspace(db, seeded):
    flags = model_registry.set_workspace_flags(db, "default", [SF, "modelgw.kimi-k3"],
                                               "op")
    disabled = sorted([SF, "modelgw.kimi-k3"])
    assert flags == {"id": "default", "name": "Default", "disabled_models": disabled,
                     "workspace_id": "default"}
    snapshot = model_catalog.current()
    assert snapshot.workspace_disabled == {"default": frozenset(disabled)}
    assert snapshot.model_enabled(SF) and not snapshot.model_enabled(SF, "default")
    assert schema.model_available("modelgw.kimi-k3") is True
    assert schema.model_available("modelgw.kimi-k3", workspace_id="default") is False
    assert schema.model_available("modelgw.kimi-k3", workspace_id="other") is True
    ids_default = {e["model_id"] for e in schema.model_catalog_entries(SF_RECORD, "default")}
    ids_other = {e["model_id"] for e in schema.model_catalog_entries(SF_RECORD, "other")}
    assert "modelgw.kimi-k3" not in ids_default and SF not in ids_default
    assert {"modelgw.kimi-k3", SF} <= ids_other
    with pytest.raises(schema.ModelRefusal) as exc:
        schema.assert_model_available("modelgw.kimi-k3", workspace_id="default")
    assert exc.value.code == "model.not_allowed" and "for this workspace" in exc.value.reason
    schema.assert_model_available("modelgw.kimi-k3", workspace_id="other")
    assert model_registry.workspace_flags(db) == {"default": disabled}
    assert model_registry.workspaces_dict(db) == [
        {"id": "default", "name": "Default", "disabled_models": disabled}]
    change = model_registry.list_changes(db)[0]
    assert change.operation == "workspace.flags" and change.target_id == "default"
    assert change.before == {"disabled_models": []} and change.after == {
        "disabled_models": disabled}
    # replace semantics, unknown ids, unknown workspace
    assert model_registry.set_workspace_flags(db, "default", [], "op")["disabled_models"] == []
    assert model_catalog.current().workspace_disabled == {}
    with pytest.raises(AppError) as exc:
        model_registry.set_workspace_flags(db, "default", ["nope"], "op")
    assert exc.value.code == "model.unknown" and exc.value.status_code == 422
    with pytest.raises(NotFoundError):
        model_registry.set_workspace_flags(db, "ghost", [], "op")


def test_delete_model_rules_and_referrers(db, seeded, monkeypatch):
    gateway = model_registry.get_provider(db, "modelgw")
    kimi = model_registry.get_model(db, gateway, "modelgw.kimi-k3")
    with pytest.raises(AppError) as exc:
        model_registry.delete_model(db, gateway, kimi, "op")
    # no row is undeletable for being "built in" — this one is refused because the suite
    # environment's failure-detection role names it
    assert exc.value.code == "model.in_use" and exc.value.status_code == 409
    acme = _acme(db)
    row = _acme_model(db, acme)
    db.add(Agent(name="uses-acme", method="zip_runtime", status="active", workspace_id="default",
                 spec={**BASE, "model_id": row.model_id}))
    db.add(Agent(name="byoc-acme", method="byoc", status="active", workspace_id="default",
                 spec={"name": "byoc-acme", "method": "byoc", "model_id": "modelgw.glm-5.3",
                       "byoc": {"allowed_models": ["modelgw.glm-5.3", row.model_id]}}))
    db.add(Agent(name="gone", method="zip_runtime", status="deleted", workspace_id="default",
                 spec={**BASE, "model_id": row.model_id}))
    from app.evaluation.models import EvalEvaluator

    db.add(EvalEvaluator(workspace_id="default", name="acme-judge", definition="judge",
                         model_id=row.model_id))
    db.commit()
    refs = model_registry.referrers(db, {row.model_id})
    assert [(r["kind"], r["name"]) for r in refs] == [
        ("agent", "uses-acme"), ("agent", "byoc-acme"), ("evaluator", "acme-judge")]
    assert all(r["model_ids"] == [row.model_id] for r in refs)
    with pytest.raises(AppError) as exc:
        model_registry.delete_model(db, acme, row, "op")
    assert exc.value.code == "model.in_use" and exc.value.status_code == 409
    assert exc.value.detail["suggest"] == "disable" and len(exc.value.detail["referrers"]) == 3
    with pytest.raises(AppError) as exc:
        model_registry.delete_provider(db, acme, "op")
    assert exc.value.code == "model_provider.in_use"
    # settings referrers: every model ROLE's effective value (the judge among
    # them); the optimizer has no model list of its own (it offers the catalog)
    monkeypatch.setattr(get_settings(), "eval_judge_model_id", "modelgw.kimi-k3")
    refs = model_registry.referrers(db, {"modelgw.kimi-k3"})
    assert [(r["kind"], r["id"]) for r in refs] == [("setting", "eval_judge_model_id"),
                                                   # the suite environment's value IS Kimi
                                                   ("setting", "eval_failure_detection_model_id")]
    assert [r.get("role") for r in refs] == ["judge", "failure_detection"]
    assert model_registry.referrers(db, {"litellm.Qwen/Qwen3.8-27B"}) == []
    # disabling stays possible while referenced; deleting works once the referrers are gone
    model_registry.update_model(db, acme, row, {"enabled": False}, "op")
    for agent in db.query(Agent):
        agent.status = "deleted"
    db.query(EvalEvaluator).delete()
    db.commit()
    version = model_registry.stamp(db)
    model_registry.delete_model(db, acme, row, "op")
    assert row.model_id not in schema.model_catalog_table()
    assert model_registry.stamp(db) == version + 1 == model_catalog.current().version
    assert model_registry.list_changes(db)[0].operation == "model.delete"
    with pytest.raises(NotFoundError):
        model_registry.get_model(db, acme, row.model_id)


# ── snapshot holder: refresh, stamp, TTL, proxies ────────────────────────────────────
@pytest.mark.litellm(registry=True)
def test_a_credential_only_journal_row_does_not_advance_the_catalog_version(db, seeded):
    """`provider.credential` rows are audit (listed by `/changes`) but excluded
    from `stamp()` — a key registration / rotation changes nothing a runtime or preset
    snapshot can observe, so it must not raise `preset_snapshot_behind` or mark every
    deployment's `catalog_version` as behind."""
    from datetime import UTC, datetime

    from app.services import model_credential

    version = model_registry.stamp(db)
    assert version == seeded.version
    assert "provider.credential" in model_registry.AUDIT_ONLY_OPERATIONS
    row = db.query(ModelProvider).filter_by(name="litellm").one()
    journaled = model_credential.record_registered_key(
        db, row, version=3, modified_at=datetime(2026, 10, 14, 12, 0, tzinfo=UTC),
        created=True, actor="admin")
    assert journaled is True
    change = model_registry.list_changes(db, limit=1)[0]
    assert change.operation == "provider.credential" and change.id > version
    assert model_registry.stamp(db) == version == model_catalog.current().version
    assert model_registry._refresher() is None  # nothing to republish for a second process
    # a no-op registration (nothing created, nothing rotated) writes no row at all
    assert model_credential.record_registered_key(
        db, row, version=3, modified_at=None, created=False, rotated=False, actor="admin"
    ) is False
    assert model_registry.list_changes(db, limit=1)[0].id == change.id
    # the next catalog-shaping write skips past the credential row's id
    _acme(db)
    assert model_registry.stamp(db) > change.id
    assert model_registry.stamp(db) == model_catalog.current().version


@pytest.mark.litellm(registry=True)
def test_probe_journal_rows_are_audit_only_and_leave_the_refresher_idle(db, seeded):
    """Two admin probes (one ok, one failed) must not advance `catalog_version`:
    no catalog content changed. `provider.probe` and `model.probe` rows are
    audit (listed by `/changes`) but excluded from `stamp()`, like `provider.credential`;
    the 30 s stamp check of a second process stays idle after them."""
    version = model_registry.stamp(db)
    assert version == seeded.version == model_catalog.current().version
    assert {"provider.probe", "model.probe"} <= model_registry.AUDIT_ONLY_OPERATIONS
    sf = db.query(ModelProvider).filter_by(name="litellm").one()
    kimi = db.query(Model).filter_by(model_id="modelgw.kimi-k3").one()
    ok = model_registry._journal(db, "provider.probe", "admin", sf.id,
                                 {"probe": dict(model_registry.PROBE_NEVER)},
                                 {"probe": {"state": "ok", "models_seen": []}})
    failed = model_registry._journal(db, "provider.probe", "admin", sf.id,
                                     {"probe": {"state": "ok"}},
                                     {"probe": {"state": "failed", "error": "401"}})
    probed = model_registry._journal(db, "model.probe", "admin", kimi.id,
                                     {"tools": True}, {"tools": True})
    db.commit()
    rows = model_registry.list_changes(db, limit=3)
    assert [r.id for r in rows] == [probed.id, failed.id, ok.id]  # all three are listed …
    assert [r.operation for r in rows] == ["model.probe", "provider.probe", "provider.probe"]
    assert probed.id > version
    assert model_registry.stamp(db) == version == model_catalog.current().version  # … no bump
    assert model_registry._refresher() is None  # nothing to republish for a second process
    # the next catalog-shaping write skips past the probe rows' ids
    _acme(db)
    assert model_registry.stamp(db) > probed.id
    assert model_registry.stamp(db) == model_catalog.current().version


def test_refresh_follows_the_journal_stamp(db, seeded):
    model_catalog.publish(model_fixtures.suite_catalog())  # a stale process
    assert model_catalog.current().version == 0
    assert model_registry._refresher().version == seeded.version
    model_registry.install_refresher()
    assert model_catalog.force_refresh().version == seeded.version
    assert model_registry._refresher() is None  # nothing changed → no republish
    _acme(db)  # a write publishes in-process AND advances the stamp
    assert model_catalog.current().version == model_registry.stamp(db) == seeded.version + 1


def test_the_refresher_compares_the_content_revision_alone(db, seeded):
    """`_refresher` reads ONE ledger stamp per check —
    the content revision. `stamp()` is the max over a subset of the rows `content_stamp()`
    covers and the journal is append-only, so an equal revision implies an equal version: a
    second `SELECT max(id)` (a version compare) could not change the outcome."""
    import sqlalchemy as sa

    from app.core.db import engine

    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        if "model_catalog_changes" in statement:
            statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        assert model_registry._refresher() is None  # idle: nothing changed
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    assert len(statements) == 1, statements
    # a personal provider moves the revision only — the refresher still reloads it
    model_catalog.publish(model_catalog.current())
    stale = model_catalog.current()
    row = model_registry.build_provider(db, {"name": "mine", "kind": "openai_compatible",
                                             "label": "Mine", "base_url": ACME_URL,
                                             "scope": "personal"}, "ada")
    model_registry.insert_provider(db, row, "ada")
    model_catalog.publish(stale)  # a second process that has not seen the write
    assert model_registry.stamp(db) == stale.version  # the version did not move …
    reloaded = model_registry._refresher()
    assert reloaded is not None and "mine" in reloaded.providers  # … the revision did


def test_ttl_stamp_check_runs_at_most_every_ttl_and_is_fail_soft(monkeypatch):
    calls: list[int] = []

    def refresher():
        calls.append(1)
        return None

    model_catalog.set_refresher(refresher)
    model_catalog.current()
    assert calls == []  # the stamp was just set by set_refresher
    monkeypatch.setattr(model_catalog, "REFRESH_TTL_S", 0.0)
    model_catalog.current()
    model_catalog.current()
    assert len(calls) == 2
    monkeypatch.setattr(model_catalog, "REFRESH_TTL_S", 30.0)
    model_catalog.current()
    assert len(calls) == 2
    assert model_catalog.force_refresh() is model_catalog.current() and len(calls) == 3

    def boom():
        raise RuntimeError("ledger locked")

    model_catalog.set_refresher(boom)
    kept = model_catalog.current()
    assert model_catalog.force_refresh() is kept  # kept, no raise
    model_catalog.reset()
    model_catalog.current()  # no refresher installed → plain read


def test_view_functions_answer_a_tuple_and_dicts_from_the_snapshot():
    """The catalogue is read through function views: each answers its shape from the
    published snapshot, with stable identity per snapshot."""
    model_catalog.reset()
    ids = schema.allowed_model_ids()
    assert isinstance(ids, tuple)
    assert ids == ("modelgw.glm-5.3", "modelgw.kimi-k3", "modelgw.glm-5", "modelgw.kimi-k2.5")
    assert "modelgw.glm-5.3" in ids and "nope" not in ids
    providers = schema.providers()
    assert set(providers) == {"modelgw"} and len(providers) == 1
    assert providers["modelgw"] is schema.providers()["modelgw"]  # stable identity per snapshot
    assert schema.provider_row("modelgw") is providers["modelgw"]
    with pytest.raises(KeyError):
        schema.provider_row("acme")
    assert set(schema.model_catalog_table()) == set(ids)
    assert set(schema.model_capabilities()) == set(ids)
    assert set(schema.model_default_max_tokens()) == set(ids)
    assert schema.model_provider("modelgw.glm-5.3") is providers["modelgw"]
    with pytest.raises(KeyError):  # outside the catalog: no provider stands in for it
        schema.model_provider("custom.byoc")
    # a variant snapshot is PUBLISHED (there is no module constant to patch) and every
    # view, guard and prose renderer follows it; `extended` leaves the source untouched
    import dataclasses

    fake = "global.example.new-model-9"
    base = model_catalog.current()
    glm = base.models["modelgw.glm-5.3"]
    variant = model_catalog.extended(
        base,
        models={fake: dataclasses.replace(glm, model_id=fake, label=fake, api_model_name=fake,
                                          default=False, vision=True)})
    assert fake not in base.models and variant.version == 0
    model_catalog.publish(variant)
    assert schema.assert_model_allowed(fake) == fake
    assert schema.allowed_model_ids()[-1] == fake and fake in schema.model_catalog_table()
    assert schema.supports_native_images(fake) is True
    assert fake in {e["model_id"] for e in schema.model_catalog_entries()}
    model_catalog.reset()
    assert fake not in schema.allowed_model_ids()


def test_views_equal_the_published_snapshot(db, seeded):
    acme = _acme(db)
    _acme_model(db, acme)
    snapshot = model_catalog.current()
    assert schema.providers() is snapshot.legacy_providers()
    assert schema.model_catalog_table() is snapshot.legacy_models()
    assert schema.model_capabilities() is snapshot.legacy_capabilities()
    assert schema.model_default_max_tokens() is snapshot.legacy_default_max_tokens()
    assert schema.allowed_model_ids() == snapshot.allowed_ids()
    assert schema.providers() == snapshot.legacy_providers()
    assert schema.catalog_version() == snapshot.version
    assert schema.model_row("acme.acme-org/Foo-7B") is snapshot.models["acme.acme-org/Foo-7B"]
    assert schema.model_row("nope") is None and schema.model_descriptor("nope") is None


# ── no secret at rest, in the journal or in any dict ─────────────────────────────────
@pytest.mark.litellm(registry=True)
def test_registry_never_stores_or_returns_a_key(db, seeded, monkeypatch):
    leak = "sk-live-LEAKED-0123456789abcdef"
    monkeypatch.setenv("LAUNCHPAD_ACME_API_KEY", leak)
    monkeypatch.setenv(SF_ENV, leak)
    acme = _acme(db)
    _acme_model(db, acme)
    model_registry.set_workspace_flags(db, "default", [SF], "op")
    payload = json.dumps(model_registry.registry_dict(db))
    journal = json.dumps([model_registry.change_dict(c) for c in model_registry.list_changes(db)])
    assert leak not in payload and leak not in journal
    assert "api_key\"" not in payload.replace("api_key_env", "") and "secret" not in payload
    # configured-ness is reported, the value never is
    page = model_registry.registry_dict(db)
    acme_out = next(p for p in page["providers"] if p["name"] == "acme")
    assert acme_out["credential_provider"] == "launchpad-acme-t1"
    assert acme_out["credential_ssm_parameter"] == "launchpad-acme-t1-api-key"
    assert "credential_source" not in acme_out and acme_out["configured"] is True
    assert acme_out["credential_env"] == "LAUNCHPAD_ACME_API_KEY"
    assert acme_out["key_version"] is None and acme_out["key_modified_at"] is None
    for table in (ModelProvider, Model):
        for row in db.query(table):
            assert leak not in json.dumps({c.name: getattr(row, c.name)
                                           for c in table.__table__.columns}, default=str)


@pytest.mark.litellm(registry=True)
def test_a_failed_provider_probe_is_warned(db, seeded):
    """A failed provider probe is surfaced as a registry warning."""
    assert model_registry.warnings(db) == []
    assert SF in schema.allowed_model_ids()
    assert not [c for c in model_registry.list_changes(db) if c.operation == "seed"]
    sf = model_registry.get_provider(db, "litellm")
    sf.probe = {"state": "failed", "error": "401 auth_failed", "checked_at": "t"}
    db.commit()
    assert [w["code"] for w in model_registry.warnings(db)] == ["probe_failed"]


def test_probe_and_credential_slots_answer_501_until_registered():
    for what, code in (("probe", "model_providers.probe_unavailable"),
                       ("credential", "model_providers.credential_unavailable")):
        with pytest.raises(AppError) as exc:
            model_registry.require_probe_hooks(what)
        assert exc.value.code == code and exc.value.status_code == 501
    assert model_registry.probe_hooks() is None
    marker = object()
    model_registry.set_probe_hooks(marker)
    assert model_registry.require_probe_hooks("probe") is marker


def test_embedding_guard_slot_is_consulted_on_default_and_disable(db, seeded):
    calls: list[str] = []

    def guard(_db, row):
        calls.append(row.model_id)
        raise AppError("embedding.reindex_required", "indices hold vectors",
                       {"indices": [{"name": "launchpad-memory", "docs": 3}]}, status_code=409)

    model_registry.set_embedding_guard(guard)
    gateway = model_registry.get_provider(db, "modelgw")
    titan = model_registry.get_model(db, gateway, "modelgw.amazon.titan-embed-text-v2:0")
    acme = _acme(db)
    other = _acme_model(db, acme, name="acme-org/Emb", kind="embedding",
                        overrides={"embedding_dimension": 1024})
    with pytest.raises(AppError) as exc:
        model_registry.update_model(db, acme, other, {"is_default": True}, "op")
    assert exc.value.code == "embedding.reindex_required" and calls == [other.model_id]
    with pytest.raises(AppError) as exc:  # the active row is the default: refused as such
        model_registry.update_model(db, gateway, titan, {"enabled": False}, "op")
    assert exc.value.code == "model.is_default"
    assert model_catalog.current().embedding_model().model_id == titan.model_id


def test_migration_restores_the_registry_indexes(tmp_path):
    import sqlalchemy as sa

    from app.core import db as db_module
    from app.core.db import Base

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'ledger.db'}")
    db_module.import_model_modules()
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(sa.text("DROP INDEX uq_workspace_model_settings_workspace_model"))
        conn.execute(sa.text("DROP INDEX ix_models_kind_enabled"))
    db_module._migrate(engine)
    db_module._migrate(engine)  # idempotent
    names = {i["name"]: i for i in sa.inspect(engine).get_indexes("workspace_model_settings")}
    assert names["uq_workspace_model_settings_workspace_model"]["unique"]
    assert "ix_workspace_model_settings_workspace_id" in names
    assert "ix_models_kind_enabled" in {i["name"] for i in sa.inspect(engine).get_indexes("models")}
    assert "workspace_model_settings" in db_module.WORKSPACE_SCOPED_TABLES
    assert "app.models.model_registry" in db_module.MODEL_MODULES
    db_module.assert_no_schema_drift(engine)
