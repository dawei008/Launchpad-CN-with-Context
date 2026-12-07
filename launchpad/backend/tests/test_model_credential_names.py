"""Model credential names carry the environment name (`core/model_credential_names.py`).

Several Launchpad environments share one account and region, and the console registers,
replaces and deletes the Identity API-key providers and SSM parameters that hold provider
keys. These tests pin the three things that keep one environment off another's keys:

1. every name is `launchpad-<provider>-<env>[-api-key]`, a member's personal one included,
   and two environments' names are disjoint;
2. an empty environment name is refused everywhere a name would be produced, instead of
   falling back to an unsuffixed name;
3. every call that reads, writes, rotates or deletes one of these objects refuses a name
   that is not this environment's BEFORE touching the account, whichever way the name
   reached it (the Advanced parameter field, a row from another environment's ledger).

The last section runs the console flows (register, replace the key, change the address,
delete) against one fake account that already holds another environment's objects under
the same provider name, and checks those objects are never named in a call.
"""

from __future__ import annotations

import itertools

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from app.core import model_credential_names as names
from app.core import naming
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.model_credential_names import EnvNameRequiredError, ForeignCredentialError
from app.models.model_registry import ModelProvider
from app.schemas import model_catalog
from app.schemas.agent import AgentSpecRequest
from app.services import agent_iam, aws_clients, model_credential, model_registry
from tests import conftest, model_fixtures
from tests import test_visibility as tv
from tests.test_model_probe import PUBLIC_IP, FakeControl, FakeSsm, _hooks
from tests.test_model_provider_keys import TYPED, TypedEndpoint, WritableSsm

app, admin, ada = tv.app, tv.admin, tv.ada

PREFIX = "/api/settings/model-providers"
URL = "https://api.ppinfra.com/v3/openai"
SPEC = {"name": "support-bot", "method": "zip_runtime", "system_prompt": "Be concise."}


@pytest.fixture(autouse=True)
def _hermetic():
    aws_clients.invalidate_provider_api_key()
    yield
    model_registry.set_probe_hooks(None)
    model_catalog.reset()
    aws_clients.invalidate_provider_api_key()


@pytest.fixture
def env(monkeypatch):
    """Switch the environment name: `env("v3")`; `env("")` is the refused empty name."""
    monkeypatch.setattr(names, "credential_env", conftest.REAL_CREDENTIAL_ENV)

    def switch(value: str) -> None:
        monkeypatch.setattr(naming, "current_env_name", lambda: value)

    return switch


@pytest.fixture
def db():
    session = SessionLocal()
    model_fixtures.seed_suite_registry(session)
    yield session
    session.close()


# ── 1. the names ─────────────────────────────────────────────────────────────────────
def test_every_name_carries_the_environment_name(env):
    env("v3")
    assert names.credential_provider_name("litellm") == "launchpad-litellm-v3"
    assert names.ssm_parameter_name("litellm") == "launchpad-litellm-v3-api-key"
    assert names.owner_credential_provider_name("u9", "ppio") == "launchpad-user-u9-ppio-v3"
    assert names.owner_ssm_parameter_name("u9", "ppio") == (
        "launchpad-user-u9-ppio-v3-api-key")
    # a generated name always passes the module's own ownership checks …
    assert names.owns_credential_provider(names.owner_credential_provider_name("u9", "ppio"))
    assert names.owns_ssm_parameter(names.owner_ssm_parameter_name("u9", "ppio"))
    # … so a user id outside [a-z0-9-] is refused where the name is built, not later
    for bad in ("u_9", "U9", "u 9", "u/9"):
        with pytest.raises(ValueError, match="cannot be part of a credential name"):
            names.owner_credential_provider_name(bad, "ppio")
        with pytest.raises(ValueError, match="cannot be part of a credential name"):
            names.owner_ssm_parameter_name(bad, "ppio")
    # a creator without a `users` row (the config admin) gets the plain, still suffixed name
    assert names.owner_credential_provider_name(None, "ppio") == "launchpad-ppio-v3"
    assert names.owner_ssm_parameter_name(None, "ppio") == "launchpad-ppio-v3-api-key"
    # every provider's names come from its registered name
    assert names.credential_provider_glob() == "launchpad-*-v3"
    assert names.ssm_parameter_glob() == "launchpad-*-v3-api-key"


HOSTILE_PROVIDERS = ("litellm", "litellm-v3", "litellm-p9", "x-v3-api-key", "v3", "p9",
                     "user-u1-ppio", "model-gateway", "a-b-c")


def test_two_environments_never_share_a_name(env):
    """Whatever a provider is called, the names one environment derives are never owned by
    another: the environment name is the last segment and holds no hyphen."""
    derived: dict[str, set[str]] = {}
    for env_name in ("v3", "n1", "v", "x2"):
        env(env_name)
        providers, parameters = set(), set()
        for provider, user in itertools.product(HOSTILE_PROVIDERS, (None, "u1", "u1-v3")):
            providers.add(names.owner_credential_provider_name(user, provider))
            parameters.add(names.owner_ssm_parameter_name(user, provider))
        assert all(names.owns_credential_provider(n) for n in providers)
        assert all(names.owns_ssm_parameter(n) for n in parameters)
        derived[env_name] = providers | parameters
    for one, other in itertools.permutations(derived, 2):
        assert derived[one].isdisjoint(derived[other]), (one, other)
        env(other)
        for name in derived[one]:
            assert not names.owns_credential_provider(name), (one, other, name)
            assert not names.owns_ssm_parameter(name), (one, other, name)


UNSUFFIXED = ("launchpad-modelgw", "launchpad-litellm", "launchpad-ppio",
              "launchpad-user-u1-ppio", "launchpad-modelgw-api-key",
              "launchpad-litellm-api-key", "launchpad-ppio-api-key", "", "litellm-v3",
              "launchpad-v3", "launchpad-litellm-v3x", "launchpad-litellm-p9",
              "launchpad-litellm-p9-api-key")


@pytest.mark.parametrize("name", UNSUFFIXED)
def test_the_unsuffixed_and_other_environments_names_are_not_this_environments(env, name):
    env("v3")
    assert not names.owns_credential_provider(name)
    assert not names.owns_ssm_parameter(name)
    with pytest.raises(ForeignCredentialError):
        names.require_own_credential_provider(name)
    with pytest.raises(ForeignCredentialError):
        names.require_own_ssm_parameter(name)


def test_a_provider_name_is_not_a_parameter_name_and_vice_versa(env):
    env("v3")
    assert names.require_own_credential_provider("launchpad-litellm-v3") == "launchpad-litellm-v3"
    assert names.require_own_ssm_parameter("launchpad-litellm-v3-api-key") == (
        "launchpad-litellm-v3-api-key")
    assert not names.owns_ssm_parameter("launchpad-litellm-v3")
    assert not names.owns_credential_provider("launchpad-litellm-v3-api-key")


# ── 2. an empty environment name is refused ──────────────────────────────────────────
NAME_FUNCTIONS = (
    lambda: names.credential_env(),  # looked up at call time: the suite seam replaces it
    lambda: names.credential_provider_name("litellm"),
    lambda: names.ssm_parameter_name("litellm"),
    lambda: names.owner_credential_provider_name("u1", "litellm"),
    lambda: names.owner_ssm_parameter_name("u1", "litellm"),
    names.credential_provider_glob,
    names.ssm_parameter_glob,
    lambda: names.owns_credential_provider("launchpad-litellm"),
    lambda: names.owns_ssm_parameter("launchpad-litellm-api-key"),
    lambda: names.require_own_credential_provider("launchpad-litellm"),
    lambda: names.require_own_ssm_parameter("launchpad-litellm-api-key"),
    agent_iam.model_credential_providers,
)


@pytest.mark.parametrize("fn", NAME_FUNCTIONS)
def test_no_name_is_produced_under_an_empty_environment_name(env, fn):
    env("")
    with pytest.raises(EnvNameRequiredError, match="environment name is empty"):
        fn()


def test_the_suite_runs_as_a_named_environment_with_the_product_function(env):
    """No test-only seam: the suite's environment is `t1`, so the product function names
    model credentials for it; with an empty name it refuses, as in production."""
    assert names.credential_env is conftest.REAL_CREDENTIAL_ENV
    assert naming.current_env_name() == conftest.MODEL_CREDENTIAL_TEST_ENV == "t1"
    assert names.credential_env() == "t1"
    env("")
    with pytest.raises(EnvNameRequiredError):
        names.credential_env()


def test_no_provider_is_built_and_no_parameter_validated_under_an_empty_name(db, env):
    env("")
    with pytest.raises(EnvNameRequiredError):
        model_registry.build_provider(
            db, {"name": "litellm", "kind": "openai_compatible", "base_url": URL}, "admin")
    with pytest.raises(EnvNameRequiredError):
        model_registry.validate_ssm_parameter("launchpad-litellm-api-key", "litellm")
    assert db.scalar(sa.select(ModelProvider).where(ModelProvider.name == "litellm")) is None


def test_no_account_call_is_made_under_an_empty_name(env):
    env("")
    control, ssm = FakeControl(existing={"launchpad-litellm"}), WritableSsm(
        {"launchpad-litellm-api-key": ("default-key", 3)})
    with pytest.raises(EnvNameRequiredError):
        model_credential.ensure_api_key_credential_provider(control, "launchpad-litellm", "k")
    with pytest.raises(EnvNameRequiredError):
        model_credential.read_ssm_parameter(ssm, "launchpad-litellm-api-key")
    with pytest.raises(EnvNameRequiredError):
        model_credential.ensure_provider_credentials(
            control, environ={"LAUNCHPAD_MODELGW_API_KEY": "k"})
    assert control.calls == [] and ssm.calls == [] and ssm.puts == [] and ssm.deletes == []


# ── 3. the guard at every call that touches the account ──────────────────────────────
FOREIGN_PROVIDERS = ("launchpad-litellm", "launchpad-modelgw", "launchpad-litellm-p9",
                     "team-key")
FOREIGN_PARAMETERS = ("launchpad-litellm-api-key", "launchpad-modelgw-api-key",
                      "launchpad-litellm-p9-api-key", "my-key")


@pytest.mark.parametrize("name", FOREIGN_PROVIDERS)
def test_create_or_rotate_refuses_another_environments_provider_before_any_call(name):
    control = FakeControl(existing={name})
    with pytest.raises(ForeignCredentialError, match="left untouched"):
        model_credential.ensure_api_key_credential_provider(control, name, "new-key")
    assert control.calls == []  # not even the read: nothing about it is this hub's business


@pytest.mark.parametrize("name", FOREIGN_PARAMETERS)
def test_the_parameter_read_refuses_another_environments_parameter_before_any_call(name):
    ssm = FakeSsm({name: ("someone-elses-key", 7)})
    with pytest.raises(ForeignCredentialError):
        model_credential.read_ssm_parameter(ssm, name)
    assert ssm.calls == []


@pytest.mark.parametrize("name", FOREIGN_PARAMETERS[:3])
def test_the_advanced_parameter_field_takes_only_this_environments_names(name):
    """An administrator may name the parameter, among this environment's. Another
    environment's name would be overwritten by the next typed key and deleted with the
    provider."""
    with pytest.raises(AppError) as exc:
        model_registry.validate_ssm_parameter(name, "litellm")
    assert exc.value.status_code == 422
    assert exc.value.code == model_registry.E_PROVIDER_INVALID_SSM
    assert exc.value.detail == {"ssm_parameter": name, "pattern": "launchpad-*-t1-api-key"}
    assert model_registry.validate_ssm_parameter(None, "litellm") == (
        "launchpad-litellm-t1-api-key")
    assert model_registry.validate_ssm_parameter("launchpad-shared-t1-api-key", "litellm") == (
        "launchpad-shared-t1-api-key")


def test_the_api_refuses_a_provider_pointed_at_another_environments_parameter(admin):
    for parameter in ("launchpad-ppio-api-key", "launchpad-ppio-p9-api-key"):
        res = admin.post(PREFIX, json={"name": "ppio", "kind": "openai_compatible",
                                       "label": "PPIO", "base_url": URL,
                                       "credential_ssm_parameter": parameter})
        assert res.status_code == 422, res.text
        assert res.json()["code"] == "model_provider.invalid_ssm_parameter"
    created = admin.post(PREFIX, json={"name": "ppio", "kind": "openai_compatible",
                                       "label": "PPIO", "base_url": URL})
    assert created.status_code == 201, created.text
    provider_id = created.json()["id"]
    moved = admin.put(f"{PREFIX}/{provider_id}",
                      json={"credential_ssm_parameter": "launchpad-ppio-api-key"})
    assert moved.status_code == 422, moved.text
    assert moved.json()["code"] == "model_provider.invalid_ssm_parameter"


def test_a_runtime_role_reaches_this_environments_credentials_only():
    assert agent_iam.model_credential_providers() == ["launchpad-*-t1"]
    # a spec names no credential of its own: the request schema refuses the key
    with pytest.raises(ValidationError):
        AgentSpecRequest(**SPEC, model_credential="launchpad-litellm-p9")


def _foreign_row(db) -> ModelProvider:
    """A provider row carrying unsuffixed names — what a ledger copied from an environment
    whose names carry no suffix would hold — with a console-written key."""
    row = model_registry.create_provider(
        db, {"name": "litellm", "kind": "openai_compatible", "label": "LiteLLM",
             "base_url": URL}, "admin")
    row.credential_provider = "launchpad-litellm"
    row.credential_ssm_parameter = "launchpad-litellm-api-key"
    row.key_entered_at = row.created_at
    row.key_version = 3
    db.commit()
    return row


def _account():
    """The other environment's objects, present in the shared account."""
    return (WritableSsm({"launchpad-litellm-api-key": ("default-key", 3)}),
            FakeControl(existing={"launchpad-litellm"}))


def test_a_typed_key_never_overwrites_another_environments_parameter(db):
    row = _foreign_row(db)
    ssm, control = _account()
    hooks = _hooks(ssm_factory=lambda ctx: ssm, control_factory=lambda ctx: control)
    with pytest.raises(AppError) as exc:
        hooks.store_api_key(db, row, TYPED, "admin")
    assert exc.value.status_code == 409
    assert exc.value.code == "model_provider.credential_not_in_environment"
    assert TYPED not in str(exc.value) and TYPED not in str(exc.value.detail)
    assert ssm.puts == [] and ssm.calls == [] and control.calls == []
    assert ssm.params == {"launchpad-litellm-api-key": ("default-key", 3)}


def test_a_typed_key_is_not_written_when_only_the_identity_name_is_foreign(db):
    """Both names are checked before the write: a row with its own parameter but another
    environment's Identity provider must not get as far as overwriting the parameter."""
    row = _foreign_row(db)
    row.credential_ssm_parameter = "launchpad-litellm-t1-api-key"
    db.commit()
    ssm, control = _account()
    hooks = _hooks(ssm_factory=lambda ctx: ssm, control_factory=lambda ctx: control)
    with pytest.raises(AppError) as exc:
        hooks.store_api_key(db, row, TYPED, "admin")
    assert exc.value.code == "model_provider.credential_not_in_environment"
    assert ssm.puts == [] and control.calls == []


def test_registering_never_reads_or_rotates_another_environments_objects(db):
    row = _foreign_row(db)
    ssm, control = _account()
    hooks = _hooks(ssm_factory=lambda ctx: ssm, control_factory=lambda ctx: control)
    with pytest.raises(AppError) as exc:
        hooks.register_credential(db, row, "admin")
    assert exc.value.status_code == 409
    assert exc.value.code == "model_provider.credential_not_in_environment"
    assert ssm.calls == [] and control.calls == []


def test_deleting_or_readdressing_never_deletes_another_environments_objects(db):
    row = _foreign_row(db)
    ssm, control = _account()
    hooks = _hooks(ssm_factory=lambda ctx: ssm, control_factory=lambda ctx: control)
    residue = hooks.forget_api_key(db, row, "admin")  # what a provider delete runs
    assert residue == {"ssm_parameter": "launchpad-litellm-api-key", "deleted": False,
                       "error": None, "skipped": "not this environment's parameter"}
    report = hooks.clear_api_key(db, row, "admin")  # what an address change runs
    assert report["ssm_deleted"] is False and report["identity_deleted"] is False
    assert "identity: not this environment's provider" in report["error"]
    assert ssm.deletes == [] and control.calls == []
    assert ssm.params == {"launchpad-litellm-api-key": ("default-key", 3)}
    assert control.providers == {"launchpad-litellm"}


def test_the_bootstrap_pass_skips_a_row_with_another_environments_names(db):
    _foreign_row(db)
    ssm, control = _account()
    logs: list[str] = []
    results = model_credential.ensure_registry_credentials(control, ssm, logs.append, db=db)
    assert results["litellm"] == {"configured": False, "name": "launchpad-litellm",
                                  "created": False, "error": "ForeignCredentialError"}
    # the pass reads this environment's rows (the suite's gateway) and nothing foreign
    assert "launchpad-litellm-api-key" not in ssm.calls
    assert all(name != "launchpad-litellm" for _, name in control.calls)
    assert any("launchpad-litellm-api-key" in line and "could not be read" in line
               for line in logs)


def test_the_bootstrap_pass_skips_a_row_whose_identity_name_alone_is_foreign(db):
    row = _foreign_row(db)
    row.credential_ssm_parameter = "launchpad-litellm-t1-api-key"
    db.commit()
    ssm = FakeSsm({"launchpad-litellm-t1-api-key": ("own-key", 1)})
    control = FakeControl(existing={"launchpad-litellm"})
    logs: list[str] = []
    results = model_credential.ensure_registry_credentials(control, ssm, logs.append, db=db)
    assert results["litellm"]["configured"] is False
    assert results["litellm"]["error"] == "ForeignCredentialError"
    assert control.calls == []
    assert any("is not this environment's" in line for line in logs)


def test_a_provider_credential_is_created_beside_another_environments_never_over_it():
    """Every bootstrap rewrites the credential of a provider whose key the host exports.
    With a shared, unsuffixed name that would replace the key of every environment in the
    account."""
    control = FakeControl(existing={"launchpad-modelgw", "launchpad-modelgw-p9"})
    results = model_credential.ensure_provider_credentials(
        control, environ={"LAUNCHPAD_MODELGW_API_KEY": "this-envs-key"})
    assert results["modelgw"]["name"] == "launchpad-modelgw-t1"
    assert control.calls == [("get", "launchpad-modelgw-t1"),
                             ("create", "launchpad-modelgw-t1")]
    again = model_credential.ensure_provider_credentials(
        control, environ={"LAUNCHPAD_MODELGW_API_KEY": "rotated"})
    assert again["modelgw"]["rotated"] is True
    assert control.calls[-1] == ("update", "launchpad-modelgw-t1")
    assert {name for _, name in control.calls} == {"launchpad-modelgw-t1"}


# ── the console flows against an account another environment already uses ────────────
OTHERS_PARAMETERS = {
    "launchpad-ppio-api-key": ("default-envs-key", 5),       # the unsuffixed environment
    "launchpad-ppio-p9-api-key": ("p9-envs-key", 2),         # another named environment
    "launchpad-modelgw-api-key": ("default-gateway", 9),
}
OTHERS_PROVIDERS = {"launchpad-ppio", "launchpad-ppio-p9", "launchpad-modelgw"}
OWN_PARAMETER, OWN_PROVIDER = "launchpad-ppio-t1-api-key", "launchpad-ppio-t1"


@pytest.fixture
def shared_account():
    """One account: the fakes start with two other environments' objects for a provider
    called `ppio`, exactly the name this environment is about to register."""
    endpoint = TypedEndpoint()
    ssm = WritableSsm(OTHERS_PARAMETERS)
    ssm.version = 20
    control = FakeControl(existing=OTHERS_PROVIDERS)
    hooks = _hooks(endpoint, ssm_factory=lambda ctx: ssm, control_factory=lambda ctx: control,
                   resolver=lambda host: [PUBLIC_IP])
    model_registry.set_probe_hooks(hooks)
    return {"endpoint": endpoint, "ssm": ssm, "control": control}


def _assert_others_untouched(world) -> None:
    ssm, control = world["ssm"], world["control"]
    for name, value in OTHERS_PARAMETERS.items():
        assert ssm.params[name] == value, name
    assert OTHERS_PROVIDERS <= control.providers
    touched = ({put["Name"] for put in ssm.puts} | set(ssm.deletes) | set(ssm.calls)
               | {tag["ResourceId"] for tag in ssm.tags} | {name for _, name in control.calls})
    assert touched <= {OWN_PARAMETER, OWN_PROVIDER}, touched


def test_register_replace_readdress_and_delete_leave_the_other_environments_alone(
        admin, shared_account):
    world = shared_account
    # register `ppio` with a typed key: a NEW parameter and a NEW Identity provider
    created = admin.post(PREFIX, json={"name": "ppio", "kind": "openai_compatible",
                                       "label": "PPIO", "base_url": URL, "api_key": TYPED})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["credential_ssm_parameter"] == OWN_PARAMETER
    assert body["credential_provider"] == OWN_PROVIDER
    assert world["ssm"].puts[0]["Name"] == OWN_PARAMETER
    assert world["ssm"].puts[0]["Overwrite"] is False
    assert world["control"].calls == [("get", OWN_PROVIDER), ("create", OWN_PROVIDER)]
    assert world["ssm"].params[OWN_PARAMETER][0] == TYPED
    _assert_others_untouched(world)

    # replace the key: an overwrite of the OWN parameter and a rotation of the OWN provider
    replacement = TYPED + "-2"
    world["endpoint"].accepted.add(replacement)
    replaced = admin.post(f"{PREFIX}/{body['id']}/credential", json={"api_key": replacement})
    assert replaced.status_code == 200, replaced.text
    assert world["ssm"].puts[-1] == {"Name": OWN_PARAMETER, "Value": replacement,
                                     "Type": "SecureString", "Overwrite": True}
    assert world["control"].calls[-1] == ("update", OWN_PROVIDER)
    _assert_others_untouched(world)

    # change the address: the stored key is cleared — the OWN parameter and provider only
    moved = admin.put(f"{PREFIX}/{body['id']}", json={"base_url": URL + "/v2"})
    assert moved.status_code == 200, moved.text
    assert world["ssm"].deletes == [OWN_PARAMETER]
    assert world["control"].calls[-1] == ("delete", OWN_PROVIDER)
    assert OWN_PARAMETER not in world["ssm"].params
    _assert_others_untouched(world)

    # enter a key again, then delete the provider: the OWN parameter goes, nothing else
    again = admin.post(f"{PREFIX}/{body['id']}/credential", json={"api_key": TYPED})
    assert again.status_code == 200, again.text
    deleted = admin.delete(f"{PREFIX}/{body['id']}")
    assert deleted.status_code in (200, 204), deleted.text
    assert world["ssm"].deletes == [OWN_PARAMETER, OWN_PARAMETER]
    assert OWN_PARAMETER not in world["ssm"].params
    _assert_others_untouched(world)


def test_a_members_personal_provider_stays_inside_the_environment(ada, shared_account):
    ada_id, client = ada
    world = shared_account
    own_parameter = f"launchpad-user-{ada_id}-ppio-t1-api-key"
    own_provider = f"launchpad-user-{ada_id}-ppio-t1"
    # the same member's personal `ppio` in the unsuffixed environment, already in the account
    world["ssm"].params[f"launchpad-user-{ada_id}-ppio-api-key"] = ("members-default-key", 4)
    world["control"].providers.add(f"launchpad-user-{ada_id}-ppio")
    created = client.post(PREFIX, json={"name": "ppio", "kind": "openai_compatible",
                                        "label": "PPIO", "base_url": URL, "api_key": TYPED})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["credential_ssm_parameter"] == own_parameter
    assert body["credential_provider"] == own_provider
    deleted = client.delete(f"{PREFIX}/{body['id']}")
    assert deleted.status_code in (200, 204), deleted.text
    ssm, control = world["ssm"], world["control"]
    assert ssm.params[f"launchpad-user-{ada_id}-ppio-api-key"] == ("members-default-key", 4)
    assert f"launchpad-user-{ada_id}-ppio" in control.providers
    touched = ({put["Name"] for put in ssm.puts} | set(ssm.deletes) | set(ssm.calls)
               | {name for _, name in control.calls})
    assert touched <= {own_parameter, own_provider}, touched
    for name, value in OTHERS_PARAMETERS.items():
        assert ssm.params[name] == value, name


# ── Connections share the Identity vault: the platform prefix is not theirs ───────────
@pytest.mark.parametrize("name", ["launchpad-litellm-p9", "launchpad-litellm",
                                  "launchpad-litellm-t1", "launchpad-modelgw"])
def test_an_api_key_connection_cannot_take_a_platform_credential_name(name):
    """A Connection under a model credential's name would be adopted by that provider's
    registration (in this or another environment) and stay deletable by its creator."""
    from app.services import identity_providers

    class Vault:
        """An EMPTY vault that records every call. A bare `MagicMock` would answer each
        list call with a truthy "next page" token, so with the refusal removed this test
        would page forever instead of failing."""

        def __init__(self) -> None:
            self.calls: list[str] = []

        def list_api_key_credential_providers(self, **kwargs):
            self.calls.append("list")
            return {"credentialProviders": []}

        def create_api_key_credential_provider(self, **kwargs):
            self.calls.append(f"create {kwargs['name']}")
            return {"name": kwargs["name"], "credentialProviderArn": "arn:fake"}

    control = Vault()
    session = SessionLocal()
    try:
        with pytest.raises(AppError) as exc:
            identity_providers.create_api_key_connection(
                control, session, "default", name=name, api_key="member-key")
    finally:
        session.rollback()
        session.close()
    assert exc.value.status_code == 422 and exc.value.code == "identity.reserved_name"
    assert "member-key" not in str(exc.value)
    assert control.calls == []  # refused before the vault is asked anything
