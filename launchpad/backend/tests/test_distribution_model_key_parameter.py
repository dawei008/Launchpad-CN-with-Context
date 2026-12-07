"""The deployment may name an existing parameter that holds the model gateway's key
(`parameters.ModelKeyParameter` of the deployment config, scripts/deploy_cn.py).

For a config that names none, no parameter is sent to the host
stack, no setting is written to the host, nothing more is asked of the account. A config
that names one sends the name to the host template (which gives the role the read of that
parameter), tells the back end through its settings, has the running back end checked for
it, and before anything is created reads the parameter's METADATA: it exists, it is a
SecureString, it is under the account's default key. The value is never read.
"""
from __future__ import annotations

import json
import shlex
from types import SimpleNamespace

import pytest

from tests.test_cn_distribution import INTERCEPTOR_OUTPUTS, REPO, config, module

GIVEN = "launchpad-litellm-api-key"
OUTPUTS = {
    "ConsoleUrl": "https://192.0.2.11:8443", "PolicyPrincipalKeyArn": "key",
    "OpsRoleName": "ops", "PrivateIp": "10.0.0.1", **INTERCEPTOR_OUTPUTS,
}


@pytest.fixture
def deploy():
    return module(REPO / "scripts/deploy_cn.py")


def _read(deploy, tmp_path, name=None):
    path, cfg = config(tmp_path)
    if name is not None:
        cfg["parameters"]["ModelKeyParameter"] = name
    path.write_text(json.dumps(cfg))
    return deploy.read_config(path)


class Ssm:
    """`ssm` with DescribeParameters only: a read of the value is an AttributeError."""

    def __init__(self, *rows):
        self.rows = list(rows)
        self.calls: list[dict] = []

    def describe_parameters(self, **kwargs):
        self.calls.append(kwargs)
        [wanted] = kwargs["ParameterFilters"]
        assert wanted["Key"] == "Name" and wanted["Option"] == "Equals"
        return {"Parameters": [row for row in self.rows if row["Name"] in wanted["Values"]]}


def _row(**changed):
    return {"Name": GIVEN, "Type": "SecureString", "KeyId": "alias/aws/ssm", **changed}


# ── a config that names none ─────────────────────────────────────────────────────────
def test_a_config_that_names_no_parameter_sends_and_asks_nothing_more(deploy, tmp_path):
    cfg = _read(deploy, tmp_path)
    sent = {p["ParameterKey"] for p in deploy.parameters(cfg)}
    assert "ModelKeyParameter" not in sent
    assert "model_key_parameter" not in deploy.policy_settings(cfg, OUTPUTS)
    script = deploy.verification_script(cfg, OUTPUTS, {"commit": "c" * 40})
    assert "model_key_parameter" not in script
    ssm = Ssm()
    deploy.require_model_key_parameter(ssm, cfg)
    assert ssm.calls == []
    # the example a new environment starts from names none either
    example = json.loads((REPO / "config/deploy-cn.example.json").read_text())
    assert "ModelKeyParameter" not in example["parameters"]


def test_an_empty_name_is_the_same_as_none(deploy, tmp_path):
    cfg = _read(deploy, tmp_path, "")
    assert "model_key_parameter" not in deploy.policy_settings(cfg, OUTPUTS)
    ssm = Ssm()
    deploy.require_model_key_parameter(ssm, cfg)
    assert ssm.calls == []


# ── a config that names one ──────────────────────────────────────────────────────────
def test_the_name_reaches_the_host_template_the_settings_and_the_host_check(deploy, tmp_path):
    cfg = _read(deploy, tmp_path, GIVEN)
    assert "ModelKeyParameter" in deploy.host_template_parameters()
    sent = {p["ParameterKey"]: p["ParameterValue"] for p in deploy.parameters(cfg)}
    assert sent["ModelKeyParameter"] == GIVEN
    assert deploy.policy_settings(cfg, OUTPUTS)["model_key_parameter"] == GIVEN
    script = deploy.verification_script(cfg, OUTPUTS, {"commit": "c" * 40})
    expected = json.loads(shlex.split(script.split("--expected ", 1)[1])[0])
    assert expected["model_key_parameter"] == GIVEN


@pytest.mark.parametrize("name", ["/shared/litellm/key", "a*", "a b",
                                  "arn:aws-cn:ssm:cn-northwest-1:123456789012:parameter/k",
                                  "x" * 129])
def test_a_name_the_role_could_not_be_given_is_refused_when_the_config_is_read(
        deploy, tmp_path, name):
    with pytest.raises(ValueError, match="ModelKeyParameter must name a flat SSM parameter"):
        _read(deploy, tmp_path, name)


def test_the_administrators_password_parameter_is_not_a_model_key(deploy, tmp_path):
    path, cfg = config(tmp_path)
    cfg["parameters"]["ModelKeyParameter"] = cfg["parameters"]["ConsolePasswordParameter"]
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="ModelKeyParameter .* ConsolePasswordParameter"):
        deploy.read_config(path)


def test_the_parameters_metadata_is_read_and_never_its_value(deploy, tmp_path):
    cfg = _read(deploy, tmp_path, GIVEN)
    ssm = Ssm(_row())
    deploy.require_model_key_parameter(ssm, cfg)
    assert ssm.calls == [{"ParameterFilters": [
        {"Key": "Name", "Option": "Equals", "Values": [GIVEN]}]}]


@pytest.mark.parametrize("rows, message", [
    ((), "does not exist"),
    ((_row(Type="String"),), "is a String, not a SecureString"),
    ((_row(KeyId="alias/team-key"),), "alias/team-key.*alias/aws/ssm.*kms:Decrypt"),
    ((_row(KeyId="arn:aws-cn:kms:cn-northwest-1:123456789012:key/0000"),), "kms:Decrypt"),
])
def test_a_parameter_the_host_could_not_read_stops_the_deployment_first(
        deploy, tmp_path, rows, message):
    cfg = _read(deploy, tmp_path, GIVEN)
    with pytest.raises(RuntimeError, match=message) as refused:
        deploy.require_model_key_parameter(Ssm(*rows), cfg)
    assert GIVEN in str(refused.value)


def test_the_check_is_part_of_what_the_script_does_before_it_creates_anything():
    """Beside the console password's own check, before the plan is printed."""
    source = (REPO / "scripts/deploy_cn.py").read_text(encoding="utf-8")
    body = source.split("def main() -> None:", 1)[1]
    assert body.index("require_model_key_parameter(ssm, cfg)") < body.index(
        "planned_state = host_state.inspect_state(")


# ── a host that exists keeps the name it was created with ────────────────────────────
def test_a_resumed_host_keeps_the_name_it_was_created_with(deploy, tmp_path):
    without, named = _read(deploy, tmp_path), _read(deploy, tmp_path, GIVEN)

    def stack(cfg, **changed):
        recorded = {**cfg["parameters"], **deploy.host_address_parameters(cfg),
                    "EnvName": cfg["environment"], "PolicyPrincipalSigningKey": "true"}
        return {"Parameters": [{"ParameterKey": k, "ParameterValue": str(v)}
                               for k, v in {**recorded, **changed}.items()]}

    # a stack without the parameter, a config that names none
    deploy.validate_host_resume(without, stack(without))
    deploy.validate_host_resume(without, stack(without, ModelKeyParameter=""))
    deploy.validate_host_resume(named, stack(named))
    for cfg, recorded in ((named, stack(without)), (without, stack(named)),
                          (named, stack(named, ModelKeyParameter="another-key"))):
        with pytest.raises(RuntimeError, match="parameters changed: ModelKeyParameter"):
            deploy.validate_host_resume(cfg, recorded)


# ── the running back end is checked for it ───────────────────────────────────────────
def test_the_host_check_compares_the_setting_and_reports_it_only_when_named():
    verify = module(REPO / "scripts/verify_deployment_host.py")
    values = dict.fromkeys(verify.SETTING_KEYS, "")
    running = SimpleNamespace(**values, model_key_parameter="")
    # a deployment that names none: the evidence gains no key
    assert "model_key_parameter" not in verify.SETTING_KEYS
    assert verify.verify_settings(running, {}) == values
    with pytest.raises(verify.VerificationError, match="model_key_parameter"):
        verify.verify_settings(running, {"model_key_parameter": GIVEN})
    running.model_key_parameter = GIVEN
    assert verify.verify_settings(running, {"model_key_parameter": GIVEN}) == {
        **values, "model_key_parameter": GIVEN}
