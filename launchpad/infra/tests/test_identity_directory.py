"""The host side of "disabling a person at the identity provider stops their console
account and keys": the template parameter that names the identity stack's administration
function, the one permission it grants, the env line the backend reads, and the boot's
early refusal of a short console password.

Backend side: backend/app/services/idp_directory.py, backend/tests/test_idp_directory.py.
"""

import re
from pathlib import Path

import pytest
from test_ec2_template import (
    CONSOLE_SECRET,
    _bootstrap_env_block,
    _load,
    _run_env_file_block,
    _script_text,
    _user_data_text,
)

FUNCTION = "coa3-v3-idp-directory"


def test_the_parameter_only_accepts_the_identity_stacks_function_name():
    parameter = _load()["Parameters"]["IdentityDirectoryFunctionName"]
    assert parameter["Default"] == ""  # optional: a console without unified sign-in has none
    assert parameter["MaxLength"] == 64  # Lambda's limit for a function name
    pattern = re.compile(parameter["AllowedPattern"])
    for accepted in ("", FUNCTION, "acme_corp-prod-idp-directory"):
        assert pattern.match(accepted), accepted
    for refused in (
        "coa3-v3-idp",  # the stack, not the function
        # the administration function: it also adds, disables and deletes accounts and
        # clients, so the host is never allowed to invoke it
        "coa3-v3-idp-init",
        "coa3-v3-idp-directory-init",
        "coa3-v3-idp-directory-extra",
        "some-other-function",
        "arn:aws-cn:lambda:cn-northwest-1:111122223333:function:coa3-v3-idp-directory",  # a name
        "coa3-v3-idp-directory:1",  # no qualifier: the grant below is on the unqualified ARN
        "*-idp-directory",  # never a wildcard in the grant
        "-idp-directory",
    ):
        assert not pattern.match(refused), refused


def test_the_instance_role_may_invoke_that_one_function_only_when_named():
    template = _load()
    assert template["Conditions"]["UseIdentityDirectory"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "IdentityDirectoryFunctionName"}, ""]}]
    }
    policy = template["Resources"]["IdentityDirectoryInvoke"]
    assert policy["Type"] == "AWS::IAM::Policy"
    assert policy["Condition"] == "UseIdentityDirectory"
    assert policy["Properties"]["Roles"] == [{"Ref": "InstanceRole"}]
    [statement] = policy["Properties"]["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "lambda:InvokeFunction"  # not lambda:*, not a list
    assert statement["Resource"] == [{
        "Fn::Sub": "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}"
                   ":function:${IdentityDirectoryFunctionName}"
    }]
    # no other policy or role of the template names the function, except the one that
    # derives the applications function's name from it (the test below)
    for name, resource in template["Resources"].items():
        named = ("IdentityDirectoryInvoke", "IdentityApplicationsInvoke")
        if name not in named and resource["Type"].startswith("AWS::IAM::"):
            assert "IdentityDirectoryFunctionName" not in str(resource), name
        if resource["Type"].startswith("AWS::IAM::"):
            assert "idp-init" not in str(resource), name


def _resolved(resource, function: str) -> str:
    """The ARN a `Fn::Sub [text, {Stem: Fn::Select [0, Fn::Split [sep, Ref]]}]` yields."""
    text, variables = resource["Fn::Sub"]
    index, split = variables["Stem"]["Fn::Select"]
    separator, source = split["Fn::Split"]
    assert source == {"Ref": "IdentityDirectoryFunctionName"}
    return text.replace("${Stem}", function.split(separator)[index])


def test_the_instance_role_may_also_decide_account_applications_and_nothing_wider():
    """The function next to the read-only one, by a name derived from it: no new
    parameter, so a running host needs no new setting (a changed UserData would not reach
    it). It is one exact function, never a pattern, and never the administration function."""
    template = _load()
    policy = template["Resources"]["IdentityApplicationsInvoke"]
    assert policy["Type"] == "AWS::IAM::Policy"
    assert policy["Condition"] == "UseIdentityDirectory"
    assert policy["Properties"]["Roles"] == [{"Ref": "InstanceRole"}]
    [statement] = policy["Properties"]["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "lambda:InvokeFunction"
    [resource] = statement["Resource"]
    prefix = "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:"
    assert _resolved(resource, FUNCTION) == prefix + "coa3-v3-idp-applications"
    assert _resolved(resource, "acme_corp-prod-idp-directory") == (
        prefix + "acme_corp-prod-idp-applications")
    assert "*" not in str(resource) and "?" not in str(resource)
    # what the backend derives is the same name (services/identity_provider.py)
    backend = (
        Path(__file__).resolve().parents[2] / "backend/app/services/identity_provider.py"
    ).read_text()
    assert '_DIRECTORY_SUFFIX = "-idp-directory"' in backend
    assert '_APPLICATIONS_SUFFIX = "-idp-applications"' in backend


def test_the_directory_needs_unified_sign_in():
    rule = _load()["Rules"]["TheIdentityDirectoryNeedsUnifiedSignIn"]
    assert rule["RuleCondition"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "IdentityDirectoryFunctionName"}, ""]}]
    }
    [assertion] = rule["Assertions"]
    assert assertion["Assert"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "UnifiedSignInSecretName"}, ""]}]
    }


def test_the_stub_hands_the_name_to_the_body():
    stub = _user_data_text()
    key = "LAUNCHPAD_BOOT_IDP_DIRECTORY_FUNCTION"
    assert f"printf '{key}=%q\\n' \"${{IdentityDirectoryFunctionName}}\"" in stub
    assert any(f"{key}=" in line for line in _bootstrap_env_block(stub))
    assert f': "${{{key}?}}"' in _script_text()  # may be empty


def test_the_name_reaches_the_backend_as_the_setting_it_reads(tmp_path):
    env = _run_env_file_block(tmp_path, directory_function=FUNCTION)
    assert env["LAUNCHPAD_OIDC_DIRECTORY_FUNCTION"] == FUNCTION
    # the line is only as good as the setting it names
    config = (_load.__globals__["TEMPLATE_PATH"].parents[2] / "backend" / "app" / "core"
              / "config.py").read_text(encoding="utf-8")
    assert re.search(r'^\s+oidc_directory_function: str = ""$', config, re.M)


def test_no_name_no_line(tmp_path):
    env = _run_env_file_block(tmp_path)
    assert "LAUNCHPAD_OIDC_DIRECTORY_FUNCTION" not in env


# ─── the console password must be a generated secret ───────────────────────────


@pytest.mark.parametrize("password", ["s3cret-pass", "x" * 19])
def test_a_short_console_password_stops_the_boot_before_anything_is_written(tmp_path, password):
    out = _run_env_file_block(tmp_path, console_secret=password, expect_exit=1)
    assert out["__stdout__"] == ""  # no env file content at all
    assert "fewer than 20 characters" in out["__stderr__"]
    assert "console-param" in out["__stderr__"]  # which parameter to fix
    assert password not in out["__stderr__"]  # never the password itself


def test_a_twenty_character_console_password_boots(tmp_path):
    env = _run_env_file_block(tmp_path, console_secret="x1" * 10)
    assert env["LAUNCHPAD_AUTH_PASSWORD"] == "x1" * 10
    assert len(CONSOLE_SECRET) >= 20


def test_the_boot_and_the_backend_agree_on_the_minimum_length():
    config = (_load.__globals__["TEMPLATE_PATH"].parents[2] / "backend" / "app" / "core"
              / "config.py").read_text(encoding="utf-8")
    assert re.search(r"^ADMIN_PASSWORD_MIN_LENGTH = 20$", config, re.M)
    assert 'if [ "${#CONSOLE_PASSWORD}" -lt 20 ]; then' in _script_text()
