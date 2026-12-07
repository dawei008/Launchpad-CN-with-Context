"""scripts/teardown.py step 2.2 — the model credentials of THIS environment, and only those.

Model credentials carry the environment name (`app/core/model_credential_names.py`:
Identity API-key providers `launchpad-<provider>-<env>`, SSM parameters
`launchpad-<provider>-<env>-api-key`), and several environments keep theirs in the one
account. Teardown removes its own and must never match another environment's: the
unsuffixed names of the
default environment, another suffix, or anything at all when it has no environment name.
Stub clients only — no AWS.
"""

from __future__ import annotations

import pytest

from app.core import model_credential_names as names
from app.core import naming
from app.core.model_credential_names import ForeignCredentialError
from tests import conftest
from tests.test_teardown_script import StubControl, StubIam, env_t1, teardown  # noqa: F401

REGION = "cn-northwest-1"
VAULT = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:token-vault/default"

# One account, four environments' objects for the same providers: this one (t1), the
# default (no suffix), p9 and n1.
OWN_PROVIDERS = ["launchpad-modelgw-t1", "launchpad-litellm-t1",
                 "launchpad-user-u1-ppio-t1"]
OTHER_PROVIDERS = [
    "launchpad-modelgw", "launchpad-litellm", "launchpad-user-u1-ppio",  # default
    "launchpad-modelgw-p9", "launchpad-litellm-p9",                      # p9
    "launchpad-modelgw-n1", "launchpad-litellm-n1",                      # n1
    "launchpad-litellm-t1x", "team-key",                                        # look-alikes
]
OWN_CONSOLE_PARAMETERS = ["launchpad-litellm-t1-api-key", "launchpad-user-u1-ppio-t1-api-key"]
OWN_OPERATOR_PARAMETER = "launchpad-modelgw-t1-api-key"  # created by hand, untagged
OTHER_PARAMETERS = [
    "launchpad-litellm-api-key", "launchpad-modelgw-api-key",  # default
    "launchpad-litellm-p9-api-key",                                    # p9
    "launchpad-litellm-n1-api-key",                                    # n1
    "launchpad-console-password", "launchpad-litellm-t1-key",          # not key parameters
]
MANAGED = [{"Key": "launchpad:managed", "Value": "true"},
           {"Key": "launchpad:provider", "Value": "litellm"}]


class _NotFound(Exception):
    pass


class StubSsm:
    """`ssm` with the three calls the step issues. Every parameter is listed whatever the
    filter says, so the test proves the NAME rule selects, not the service-side filter."""

    class exceptions:  # noqa: N801 — boto3's attribute name
        ParameterNotFound = _NotFound

    def __init__(self, parameters: dict[str, list[dict]], *, page_size: int = 2) -> None:
        self.parameters = dict(parameters)  # name -> tags
        self.page_size = page_size
        self.describe_calls: list[dict] = []
        self.tag_reads: list[str] = []
        self.deletes: list[str] = []

    def describe_parameters(self, **kwargs):
        self.describe_calls.append(kwargs)
        names_ = sorted(self.parameters)
        start = int(kwargs.get("NextToken") or 0)
        page = names_[start:start + self.page_size]
        out = {"Parameters": [{"Name": n} for n in page]}
        if start + self.page_size < len(names_):
            out["NextToken"] = str(start + self.page_size)
        return out

    def list_tags_for_resource(self, ResourceType, ResourceId):  # noqa: N803
        assert ResourceType == "Parameter"
        self.tag_reads.append(ResourceId)
        return {"TagList": list(self.parameters[ResourceId])}

    def delete_parameter(self, Name):  # noqa: N803
        self.deletes.append(Name)
        if Name not in self.parameters:
            raise _NotFound(Name)
        del self.parameters[Name]
        return {}


def _control() -> StubControl:
    return StubControl(api_key_providers=[
        {"name": name, "credentialProviderArn": f"{VAULT}/apikeycredentialprovider/{name}"}
        for name in [*OTHER_PROVIDERS, *OWN_PROVIDERS]
    ])


def _ssm() -> StubSsm:
    parameters = {name: list(MANAGED) for name in [*OWN_CONSOLE_PARAMETERS, *OTHER_PARAMETERS]}
    parameters[OWN_OPERATOR_PARAMETER] = []
    return StubSsm(parameters)


def _wire(monkeypatch, control, ssm, iam=None):
    clients = {"bedrock-agentcore-control": control, "ssm": ssm, "iam": iam or StubIam()}

    def no_stack(region, name=None):
        raise Exception("ValidationError: Stack does not exist")

    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: clients[service])
    monkeypatch.setattr(teardown.bs, "get_stack_outputs", no_stack)
    monkeypatch.setattr(teardown.time, "sleep", lambda _s: None)
    monkeypatch.delenv(teardown.EC2_STACK_NAME_ENV, raising=False)


def _credential_targets(targets) -> list[tuple[str, str]]:
    return [(kind, identifier) for kind, identifier, _ in targets
            if kind in (teardown.MODEL_CREDENTIAL_KIND, teardown.MODEL_KEY_PARAMETER_KIND)]


def test_only_this_environments_model_credentials_are_listed(monkeypatch):
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    targets = teardown._model_credential_targets(control, REGION)
    assert _credential_targets(targets) == [
        *[(teardown.MODEL_CREDENTIAL_KIND, name) for name in OWN_PROVIDERS],
        *[(teardown.MODEL_KEY_PARAMETER_KIND, name) for name in OWN_CONSOLE_PARAMETERS],
    ]
    listed = {identifier for _, identifier, _ in targets}
    assert listed.isdisjoint(OTHER_PROVIDERS) and listed.isdisjoint(OTHER_PARAMETERS)
    # the description of a provider is its ARN, so the operator sees exactly what goes
    assert all(desc.endswith(f"/{identifier}") for kind, identifier, desc in targets
               if kind == teardown.MODEL_CREDENTIAL_KIND)
    # every page was read, and tags were read only for this environment's parameters
    assert len(ssm.describe_calls) == 5 and "NextToken" in ssm.describe_calls[-1]  # 9 / 2
    assert ssm.describe_calls[0]["ParameterFilters"] == [
        {"Key": "Name", "Option": "BeginsWith", "Values": ["launchpad-"]}]
    assert sorted(ssm.tag_reads) == sorted([*OWN_CONSOLE_PARAMETERS, OWN_OPERATOR_PARAMETER])


def test_an_operator_created_parameter_is_kept_and_named(monkeypatch, capsys):
    """The Global Bedrock key parameter is created by hand before the first deploy
    (deploy.md §1) and carries no `launchpad:managed` tag: teardown says so and keeps it."""
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    targets = teardown._model_credential_targets(control, REGION)
    assert OWN_OPERATOR_PARAMETER not in {identifier for _, identifier, _ in targets}
    out = capsys.readouterr().out
    assert f"keeping SSM parameter {OWN_OPERATOR_PARAMETER}" in out
    assert "launchpad:managed" in out and "by hand" in out
    assert not any(name in out for name in OTHER_PARAMETERS)  # others are not even mentioned


def test_another_environment_name_selects_that_environments_objects(monkeypatch):
    monkeypatch.setattr(naming, "current_env_name", lambda: "n1")
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    assert _credential_targets(teardown._model_credential_targets(control, REGION)) == [
        (teardown.MODEL_CREDENTIAL_KIND, "launchpad-modelgw-n1"),
        (teardown.MODEL_CREDENTIAL_KIND, "launchpad-litellm-n1"),
        (teardown.MODEL_KEY_PARAMETER_KIND, "launchpad-litellm-n1-api-key"),
    ]


def test_a_frozen_environment_name_lists_nothing_and_asks_nothing(monkeypatch):
    """The default environment's objects are in the account, but its name is frozen: a process
    configured as `default` is refused before a single list call, so none of them becomes a
    deletion target."""
    monkeypatch.setattr(names, "credential_env", conftest.REAL_CREDENTIAL_ENV)
    monkeypatch.setattr(naming, "current_env_name", lambda: "default")
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    with pytest.raises(ValueError, match="frozen environment"):
        teardown._model_credential_targets(control, REGION)
    assert ssm.describe_calls == [] and ssm.tag_reads == [] and ssm.deletes == []


def test_without_an_environment_name_nothing_is_listed_and_nothing_is_asked(monkeypatch):
    """The unsuffixed names belong to the default environment. A teardown that has no
    environment name must not fall back to them — it lists no model credential at all."""
    monkeypatch.setattr(names, "credential_env", conftest.REAL_CREDENTIAL_ENV)
    monkeypatch.setattr(naming, "current_env_name", lambda: "")
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    assert teardown._model_credential_targets(control, REGION) == []
    assert ssm.describe_calls == [] and ssm.tag_reads == []


def test_collect_targets_places_them_after_the_roles(monkeypatch):
    iam = StubIam()
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm, iam)
    targets = teardown.collect_targets(REGION)
    assert _credential_targets(targets) == [
        *[(teardown.MODEL_CREDENTIAL_KIND, name) for name in OWN_PROVIDERS],
        *[(teardown.MODEL_KEY_PARAMETER_KIND, name) for name in OWN_CONSOLE_PARAMETERS],
    ]


def test_discovery_is_best_effort(monkeypatch):
    """A listing that fails keeps what it could not list; the rest of the teardown goes on."""
    class Denied(StubControl):
        def list_api_key_credential_providers(self, **kwargs):
            raise RuntimeError("AccessDeniedException")

    ssm = _ssm()
    _wire(monkeypatch, Denied(), ssm)
    assert _credential_targets(teardown._model_credential_targets(Denied(), REGION)) == [
        (teardown.MODEL_KEY_PARAMETER_KIND, name) for name in OWN_CONSOLE_PARAMETERS]

    control = _control()
    clients = {"bedrock-agentcore-control": control}  # no ssm client at all
    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: clients[service])
    assert _credential_targets(teardown._model_credential_targets(control, REGION)) == [
        (teardown.MODEL_CREDENTIAL_KIND, name) for name in OWN_PROVIDERS]

    class UnreadableTags(StubSsm):
        def list_tags_for_resource(self, **kwargs):
            raise RuntimeError("AccessDeniedException")

    unreadable = UnreadableTags({name: list(MANAGED) for name in OWN_CONSOLE_PARAMETERS})
    _wire(monkeypatch, control, unreadable)
    # a parameter whose tags cannot be read is not known to be the console's: kept
    assert [kind for kind, _ in _credential_targets(
        teardown._model_credential_targets(control, REGION))] == (
            [teardown.MODEL_CREDENTIAL_KIND] * len(OWN_PROVIDERS))


def test_delete_target_deletes_the_provider_and_the_parameter(monkeypatch):
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    teardown.delete_target(teardown.MODEL_CREDENTIAL_KIND, "launchpad-litellm-t1", REGION)
    teardown.delete_target(teardown.MODEL_KEY_PARAMETER_KIND, "launchpad-litellm-t1-api-key",
                           REGION)
    assert control.ops("delete_api_key_credential_provider") == [
        {"name": "launchpad-litellm-t1"}]
    assert ssm.deletes == ["launchpad-litellm-t1-api-key"]
    # an already-deleted parameter is not an error (a re-run after a partial teardown)
    teardown.delete_target(teardown.MODEL_KEY_PARAMETER_KIND, "launchpad-litellm-t1-api-key",
                           REGION)


@pytest.mark.parametrize("kind_attr, identifier", [
    ("MODEL_CREDENTIAL_KIND", "launchpad-litellm"),
    ("MODEL_CREDENTIAL_KIND", "launchpad-modelgw"),
    ("MODEL_CREDENTIAL_KIND", "launchpad-litellm-p9"),
    ("MODEL_KEY_PARAMETER_KIND", "launchpad-litellm-api-key"),
    ("MODEL_KEY_PARAMETER_KIND", "launchpad-litellm-p9-api-key"),
    ("MODEL_KEY_PARAMETER_KIND", "launchpad-console-password"),
])
def test_delete_target_refuses_another_environments_name_before_any_call(
        monkeypatch, kind_attr, identifier):
    """The second lock: even handed a foreign name, the delete branch calls nothing."""
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    with pytest.raises(ForeignCredentialError):
        teardown.delete_target(getattr(teardown, kind_attr), identifier, REGION)
    assert control.ops("delete_api_key_credential_provider") == []
    assert ssm.deletes == []


def test_a_full_teardown_leaves_the_other_environments_credentials_in_place(
        monkeypatch, capsys, env_t1):  # noqa: F811 — the fixture: a named environment
    control, ssm = _control(), _ssm()
    _wire(monkeypatch, control, ssm)
    monkeypatch.setattr("sys.argv", ["teardown.py", "--env", "t1", "--yes", "--region", REGION])
    assert teardown.main() == 0
    deleted_providers = [kw["name"] for kw in control.ops("delete_api_key_credential_provider")]
    assert deleted_providers == OWN_PROVIDERS
    assert ssm.deletes == OWN_CONSOLE_PARAMETERS
    # everything that is not this environment's console-written key is still there
    assert set(ssm.parameters) == {*OTHER_PARAMETERS, OWN_OPERATOR_PARAMETER}
    assert set(deleted_providers).isdisjoint(OTHER_PROVIDERS)
    out = capsys.readouterr().out
    assert "[model-credential] launchpad-modelgw-t1" in out
    assert "[model-key-parameter] launchpad-litellm-t1-api-key" in out
    for other in [*OTHER_PROVIDERS, *OTHER_PARAMETERS]:
        assert f"] {other} " not in out and f"] {other}…" not in out, other
