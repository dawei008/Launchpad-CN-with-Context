"""The model gateway's key in a parameter the operator already has (`model_key_parameter`).

The model gateway belongs to no environment, so its key need not be copied into a
`launchpad-<provider>-<env>-api-key` parameter for every environment: a deployment may
name ONE existing SecureString, and an administrator may then point a shared provider at
it. These tests pin what that adds and what it must not change:

1. without the setting the read rules are the ownership rules (`reads_*` is `owns_*`);
2. with it, that one name — and no other foreign name — passes the registry's validation
   and the one function that reads a parameter;
3. the parameter is read, never written, tagged or deleted: a typed key is refused before
   anything is probed or stored, deleting the provider or changing its address leaves the
   parameter, and the teardown neither lists nor deletes it;
4. a member's personal provider cannot be pointed at it.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from app.core import model_credential_names as names
from app.core.config import Settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.model_credential_names import ForeignCredentialError
from app.models.model_registry import ModelProvider
from app.schemas import model_catalog
from app.services import aws_clients, model_credential, model_registry
from tests import model_fixtures
from tests import test_visibility as tv
from tests.test_model_probe import FakeSsm
from tests.test_model_provider_keys import TYPED, world  # noqa: F401 — a fixture

app, admin, ada = tv.app, tv.admin, tv.ada

PREFIX = "/api/settings/model-providers"
URL = "https://api.ppinfra.com/v3/openai"
#: the operator's parameter: here an unsuffixed name, which every other rule of this
#: environment refuses
GIVEN = "launchpad-litellm-api-key"
GATEWAY_KEY = "gateway-key-SHARED-0a1b2c3d4e5f6789"  # a made-up value
OTHER_FOREIGN = ("launchpad-modelgw-api-key", "launchpad-litellm-p9-api-key", "my-key",
                 GIVEN + "x", "x" + GIVEN, GIVEN.upper())
OWN = "launchpad-litellm-t1-api-key"


@pytest.fixture(autouse=True)
def _hermetic():
    aws_clients.invalidate_provider_api_key()
    yield
    model_registry.set_probe_hooks(None)
    model_catalog.reset()
    aws_clients.invalidate_provider_api_key()


@pytest.fixture
def given(monkeypatch):
    monkeypatch.setattr(names, "operator_ssm_parameter", lambda: GIVEN)


@pytest.fixture
def db():
    session = SessionLocal()
    model_fixtures.seed_suite_registry(session)
    yield session
    session.close()


def _gateway(admin, **more):
    return admin.post(PREFIX, json={"name": "litellm", "kind": "openai_compatible",
                                    "label": "LiteLLM", "base_url": URL,
                                    "credential_ssm_parameter": GIVEN, **more})


# ── the setting ──────────────────────────────────────────────────────────────────────
def test_the_setting_is_empty_unless_the_deployment_names_a_parameter(monkeypatch):
    assert Settings(env_name="t1").model_key_parameter == ""
    assert names.operator_ssm_parameter() == ""
    monkeypatch.setenv("LAUNCHPAD_MODEL_KEY_PARAMETER", GIVEN)
    assert Settings(env_name="t1").model_key_parameter == GIVEN


@pytest.mark.parametrize("value", ["/shared/litellm/key", "a b", "a*", "x" * 129,
                                   "arn:aws-cn:ssm:cn-northwest-1:111122223333:parameter/k"])
def test_the_setting_takes_a_flat_parameter_name_only(value):
    """The host role is given `parameter/<name>` for exactly this name: a path, a
    wildcard or an ARN would not be the resource the role may read."""
    with pytest.raises(ValidationError, match="model_key_parameter"):
        Settings(env_name="t1", model_key_parameter=value)


# ── 1. without the setting nothing changes ───────────────────────────────────────────
@pytest.mark.parametrize("name", [GIVEN, *OTHER_FOREIGN, OWN, "launchpad-user-u1-ppio-t1-api-key",
                                  "", None])
def test_without_the_setting_what_is_read_is_what_is_owned(name):
    assert names.reads_ssm_parameter(name) is names.owns_ssm_parameter(name)


def test_without_the_setting_the_operators_name_is_refused():
    with pytest.raises(AppError) as exc:
        model_registry.validate_ssm_parameter(GIVEN, "litellm")
    assert exc.value.code == model_registry.E_PROVIDER_INVALID_SSM
    assert exc.value.detail == {"ssm_parameter": GIVEN, "pattern": "launchpad-*-t1-api-key"}
    ssm = FakeSsm({GIVEN: (GATEWAY_KEY, 3)})
    with pytest.raises(ForeignCredentialError):
        model_credential.read_ssm_parameter(ssm, GIVEN)
    assert ssm.calls == []


# ── 2. with it: this one name is read ────────────────────────────────────────────────
def test_the_named_parameter_is_read_and_is_not_owned(given):
    assert names.reads_ssm_parameter(GIVEN)
    assert names.require_readable_ssm_parameter(GIVEN) == GIVEN
    assert not names.owns_ssm_parameter(GIVEN)
    with pytest.raises(ForeignCredentialError):
        names.require_own_ssm_parameter(GIVEN)
    assert names.reads_ssm_parameter(OWN) and names.owns_ssm_parameter(OWN)


@pytest.mark.parametrize("name", OTHER_FOREIGN)
def test_no_other_foreign_name_is_read(given, name):
    assert not names.reads_ssm_parameter(name)
    with pytest.raises(ForeignCredentialError) as exc:
        names.require_readable_ssm_parameter(name)
    # the refusal says both things this environment reads
    assert "launchpad-*-t1-api-key" in str(exc.value) and GIVEN in str(exc.value)
    ssm = FakeSsm({name: ("someone-elses-key", 7)})
    with pytest.raises(ForeignCredentialError):
        model_credential.read_ssm_parameter(ssm, name)
    assert ssm.calls == []
    with pytest.raises(AppError) as refused:
        model_registry.validate_ssm_parameter(name, "litellm")
    assert refused.value.code == model_registry.E_PROVIDER_INVALID_SSM
    assert refused.value.detail == {"ssm_parameter": name, "pattern": "launchpad-*-t1-api-key",
                                    "model_key_parameter": GIVEN}


def test_the_named_parameter_is_chosen_never_the_default(given):
    """A provider registered without a parameter name keeps its own derived one: the
    gateway's key goes only to the provider an administrator pointed at it, never to
    another address because a key was left empty."""
    assert model_registry.validate_ssm_parameter(GIVEN, "litellm") == GIVEN
    assert model_registry.validate_ssm_parameter(None, "litellm") == OWN
    assert model_registry.validate_ssm_parameter("", "ppio") == "launchpad-ppio-t1-api-key"
    assert names.ssm_parameter_name("litellm") == OWN


def test_an_administrator_registers_the_gateway_from_the_named_parameter(given, admin, world):  # noqa: F811
    ssm, control = world["ssm"], world["control"]
    ssm.params[GIVEN] = (GATEWAY_KEY, 3)
    created = _gateway(admin)
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["credential_ssm_parameter"] == GIVEN
    # the Identity provider stays this environment's own: the key is copied there
    assert row["credential_provider"] == "launchpad-litellm-t1"
    assert ssm.calls == [] and control.calls == []  # creating touches nothing
    registered = admin.post(f"{PREFIX}/{row['id']}/credential")
    assert registered.status_code == 200, registered.text
    assert registered.json()["configured"] is True and registered.json()["key_version"] == 3
    assert ssm.calls == [GIVEN]
    assert control.calls == [("get", "launchpad-litellm-t1"), ("create", "launchpad-litellm-t1")]
    assert ssm.puts == [] and ssm.tags == [] and ssm.deletes == []
    assert GATEWAY_KEY not in created.text + registered.text + world["caplog"].text


def test_the_hubs_own_model_calls_read_the_named_parameter(given, admin, world, monkeypatch):  # noqa: F811
    """The probe of a provider sends the key the hub resolves for it
    (`aws_clients.provider_api_key`): for a provider that reads the named parameter, that
    parameter's value, to that provider's address and nowhere else."""
    from tests.test_model_provider_keys import _real_hub_resolver

    ssm, endpoint = world["ssm"], world["endpoint"]
    ssm.params[GIVEN] = (GATEWAY_KEY, 3)
    endpoint.accepted.add(GATEWAY_KEY)
    _real_hub_resolver(monkeypatch, world)
    row = _gateway(admin).json()
    assert admin.post(f"{PREFIX}/{row['id']}/credential").status_code == 200
    ssm.calls.clear()
    probe = admin.post(f"{PREFIX}/{row['id']}/probe")
    assert probe.status_code == 200 and probe.json()["state"] == "ok", probe.text
    assert endpoint.sent_keys == [GATEWAY_KEY] and ssm.calls == [GIVEN]
    assert aws_clients.provider_api_key("litellm") == GATEWAY_KEY
    assert ssm.puts == [] and ssm.deletes == []
    assert GATEWAY_KEY not in probe.text + world["caplog"].text


def test_the_bootstrap_pass_registers_a_row_that_reads_the_named_parameter(given, db):
    from tests.test_model_probe import FakeControl

    row = model_registry.create_provider(
        db, {"name": "litellm", "kind": "openai_compatible", "label": "LiteLLM",
             "base_url": URL, "credential_ssm_parameter": GIVEN}, "admin")
    ssm, control = FakeSsm({GIVEN: (GATEWAY_KEY, 3)}), FakeControl()
    logs: list[str] = []
    results = model_credential.ensure_registry_credentials(control, ssm, logs.append, db=db)
    assert results[row.name]["configured"] is True and results[row.name]["key_version"] == 3
    assert GIVEN in ssm.calls and ("create", "launchpad-litellm-t1") in control.calls
    assert GATEWAY_KEY not in "\n".join(logs)


# ── 3. read, never written or deleted ────────────────────────────────────────────────
def test_a_key_typed_at_creation_is_refused_before_anything_is_probed_or_stored(
        given, admin, world):  # noqa: F811
    world["ssm"].params[GIVEN] = (GATEWAY_KEY, 3)
    res = _gateway(admin, api_key=TYPED)
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "model_provider.key_parameter_read_only"
    assert res.json()["detail"] == {"ssm_parameter": GIVEN, "own": OWN}
    assert admin.get(f"{PREFIX}/litellm").status_code == 404  # no row was left behind
    assert world["endpoint"].requests == [] and world["endpoint"].sent_keys == []
    assert world["ssm"].puts == [] and world["ssm"].calls == [] and world["control"].calls == []
    assert world["ssm"].params == {GIVEN: (GATEWAY_KEY, 3)}
    assert TYPED not in res.text + world["caplog"].text


@pytest.mark.parametrize("replace", ["credential", "put"])
def test_a_replacement_key_is_refused_for_a_provider_that_reads_the_named_parameter(
        given, admin, world, replace):  # noqa: F811
    world["ssm"].params[GIVEN] = (GATEWAY_KEY, 3)
    row = _gateway(admin).json()
    assert admin.post(f"{PREFIX}/{row['id']}/credential").status_code == 200
    before = (list(world["ssm"].calls), list(world["control"].calls))
    if replace == "credential":
        res = admin.post(f"{PREFIX}/{row['id']}/credential", json={"api_key": TYPED})
    else:
        res = admin.put(f"{PREFIX}/{row['id']}", json={"api_key": TYPED})
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "model_provider.key_parameter_read_only"
    assert world["endpoint"].sent_keys == []  # the typed key was not even probed
    assert world["ssm"].puts == [] and world["ssm"].params == {GIVEN: (GATEWAY_KEY, 3)}
    assert (world["ssm"].calls, world["control"].calls) == before
    assert TYPED not in res.text + world["caplog"].text


def test_a_typed_key_goes_to_the_providers_own_parameter_once_it_is_repointed(
        given, admin, world):  # noqa: F811
    """The way out the refusal names: give the provider its own parameter in the same
    request, and the key is written there. The operator's parameter is not touched."""
    world["ssm"].params[GIVEN] = (GATEWAY_KEY, 3)
    row = _gateway(admin).json()
    res = admin.put(f"{PREFIX}/{row['id']}",
                    json={"credential_ssm_parameter": OWN, "api_key": TYPED})
    assert res.status_code == 200, res.text
    assert res.json()["credential_ssm_parameter"] == OWN
    assert [put["Name"] for put in world["ssm"].puts] == [OWN]
    assert world["ssm"].params[GIVEN] == (GATEWAY_KEY, 3)


def test_deleting_the_provider_or_changing_its_address_leaves_the_named_parameter(
        given, admin, world):  # noqa: F811
    world["ssm"].params[GIVEN] = (GATEWAY_KEY, 3)
    row = _gateway(admin).json()
    assert admin.post(f"{PREFIX}/{row['id']}/credential").status_code == 200
    moved = admin.put(f"{PREFIX}/{row['id']}", json={"base_url": "https://gw2.example.com/v1"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["configured"] is False  # the key is never carried to a new address
    assert admin.delete(f"{PREFIX}/{row['id']}").status_code == 204
    assert world["ssm"].deletes == [] and world["ssm"].puts == []
    assert world["ssm"].params == {GIVEN: (GATEWAY_KEY, 3)}


def test_the_teardown_neither_lists_nor_deletes_the_named_parameter(given, monkeypatch):
    from tests import test_teardown_model_credentials as credentials

    teardown = credentials.teardown
    # even carrying the console's tag: the name is not this environment's
    ssm = credentials.StubSsm({GIVEN: credentials.MANAGED, OWN: credentials.MANAGED})
    control = credentials.StubControl(api_key_providers=[])
    credentials._wire(monkeypatch, control, ssm)
    targets = teardown._model_credential_targets(control, credentials.REGION)
    assert credentials._credential_targets(targets) == [
        (teardown.MODEL_KEY_PARAMETER_KIND, OWN)]
    with pytest.raises(ForeignCredentialError):
        teardown.delete_target(teardown.MODEL_KEY_PARAMETER_KIND, GIVEN, credentials.REGION)
    assert ssm.deletes == [] and ssm.tag_reads == [OWN]


# ── 4. a member's provider cannot name it ────────────────────────────────────────────
def test_a_personal_provider_cannot_be_pointed_at_the_named_parameter(given, ada, world):  # noqa: F811
    _, member = ada
    world["ssm"].params[GIVEN] = (GATEWAY_KEY, 3)
    res = member.post(PREFIX, json={"name": "mine", "kind": "openai_compatible", "label": "Mine",
                                    "base_url": URL, "credential_ssm_parameter": GIVEN})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "model_provider.invalid_ssm_parameter"
    db = SessionLocal()
    try:
        assert db.scalar(sa.select(ModelProvider).where(ModelProvider.name == "mine")) is None
    finally:
        db.close()
    assert world["ssm"].calls == []


def test_a_refused_read_of_the_named_parameter_names_it_and_not_the_environments_family(
        given, admin, world):  # noqa: F811
    """A parameter under a customer managed key, or a host stack without the parameter:
    the line an administrator reads says which grant is missing."""
    world["ssm"].params[GIVEN] = (GATEWAY_KEY, 3)
    row = _gateway(admin).json()
    world["ssm"].error = "AccessDeniedException"
    res = admin.post(f"{PREFIX}/{row['id']}/credential")
    assert res.status_code == 502, res.text
    assert res.json()["code"] == "model_provider.ssm_read_failed"
    message = res.json()["message"]
    assert GIVEN in message and "ModelKeyParameter" in message and "kms:Decrypt" in message
    assert "launchpad-*-t1-api-key" not in message
    assert model_credential.read_grant(OWN) == "launchpad-*-t1-api-key"
