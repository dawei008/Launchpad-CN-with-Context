"""infra/ec2/unified-signin-env.sh: the backend's unified sign-in settings from the
credentials document and the CA certificate the identity stack published.

Hermetic — a fake `aws` on PATH answers the two reads from files, real openssl makes the
CA; no AWS. Also the template side: the two parameters, the read permission limited to
that one secret and that one parameter, the rules, and where the boot script puts the
helper's output.
"""

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from test_ec2_template import (
    _bootstrap_env_block,
    _load,
    _script_text,
    _user_data_text,
)

SCRIPT = Path(__file__).resolve().parents[1] / "ec2" / "unified-signin-env.sh"
SECRET = "coa3-v3-idp/login/launchpad-web"
CA_PARAMETER = "/coa3/v3/entry/ca-certificate"
CLIENT_SECRET = "Zx9cliEntSecRet0123456789abcdefgh"
DOCUMENT = {
    "clientId": "launchpad-web",
    "clientSecret": CLIENT_SECRET,
    "issuer": "https://203.0.113.10:8443/idp/realms/platform",
    "redirectUris": ["https://203.0.113.170:8443/api/auth/oidc/callback"],
    "postLogoutRedirectUris": ["https://203.0.113.170:8443/"],
    "audience": "coa-mcp-delegated",
    "accessTokenLifespanSeconds": 900,
}

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")

FAKE_AWS = """#!/usr/bin/env bash
# stands in for the AWS CLI: records each call, answers the two reads from files
printf '%s\\n' "$*" >>"$FAKE_AWS_CALLS"
count=$(wc -l <"$FAKE_AWS_CALLS")
if [ "$count" -le "${FAKE_AWS_FAIL_FIRST:-0}" ]; then
  echo "An error occurred (AccessDeniedException) when calling the operation" >&2
  exit 254
fi
case "$1 $2" in
  "secretsmanager get-secret-value") cat "$FAKE_AWS_SECRET" ;;
  "ssm get-parameter") cat "$FAKE_AWS_CA" ;;
  *) echo "unexpected call: $*" >&2; exit 97 ;;
esac
"""


@pytest.fixture(scope="module")
def ca_pem(tmp_path_factory) -> str:
    root = tmp_path_factory.mktemp("ca")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-days", "3", "-subj", "/CN=test entry CA", "-keyout", "ca.key", "-out",
         "ca.pem"],
        cwd=root, check=True, capture_output=True,
    )
    return (root / "ca.pem").read_text(encoding="utf-8")


def run(tmp_path: Path, document, ca: str, *extra: str, fail_first: int = 0, args=None):
    """Run the script; returns (process, the fake CLI's calls, the CA output path)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "aws"
    fake.write_text(FAKE_AWS, encoding="utf-8")
    fake.chmod(0o755)
    value = document if isinstance(document, str) else json.dumps(document)
    (tmp_path / "secret.json").write_text(value, encoding="utf-8")
    (tmp_path / "ca-in.pem").write_text(ca, encoding="utf-8")
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    ca_out = tmp_path / "out" / "entry-ca.pem"
    ca_out.parent.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_AWS_SECRET": str(tmp_path / "secret.json"),
        "FAKE_AWS_CA": str(tmp_path / "ca-in.pem"),
        "FAKE_AWS_CALLS": str(calls),
        "FAKE_AWS_FAIL_FIRST": str(fail_first),
        "UNIFIED_SIGNIN_RETRY_SECONDS": "0",
    }
    if args is None:
        args = ("--secret", SECRET, "--ca-parameter", CA_PARAMETER, "--region",
                "cn-northwest-1", "--ca-out", str(ca_out), *extra)
    out = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env)
    return out, calls.read_text(encoding="utf-8").splitlines(), ca_out


def test_script_parses_is_executable_and_shellcheck_clean():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    subprocess.run(["shellcheck", "-S", "warning", str(SCRIPT)], check=True)


@needs_openssl
def test_prints_the_env_lines_and_writes_the_ca(tmp_path, ca_pem):
    out, calls, ca_out = run(tmp_path, DOCUMENT, ca_pem)
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == [
        "LAUNCHPAD_OIDC_ISSUER=https://203.0.113.10:8443/idp/realms/platform",
        "LAUNCHPAD_OIDC_CLIENT_ID=launchpad-web",
        f"LAUNCHPAD_OIDC_CLIENT_SECRET={CLIENT_SECRET}",
        f"LAUNCHPAD_OIDC_CA_BUNDLE={ca_out}",
        # the address the identity stack registered, not one the host guessed
        "LAUNCHPAD_PUBLIC_BASE_URL=https://203.0.113.170:8443",
    ]
    assert ca_out.read_text(encoding="utf-8") == ca_pem
    assert (ca_out.stat().st_mode & 0o777) == 0o644  # the backend runs as another user
    assert calls == [
        f"secretsmanager get-secret-value --secret-id {SECRET} --query SecretString "
        "--region cn-northwest-1 --output text",
        f"ssm get-parameter --name {CA_PARAMETER} --query Parameter.Value "
        "--region cn-northwest-1 --output text",
    ]
    assert CLIENT_SECRET not in out.stderr  # stdout goes to the env file; stderr to the log


@needs_openssl
def test_the_output_is_what_the_backend_settings_accept(tmp_path, ca_pem):
    """The five lines, as the service's environment, satisfy the backend's own start-up
    validation of a unified sign-in configuration (`Settings._oidc_is_fully_configured`)."""
    out, _, _ = run(tmp_path, DOCUMENT, ca_pem)
    values = dict(line.split("=", 1) for line in out.stdout.splitlines())
    assert values["LAUNCHPAD_OIDC_ISSUER"].startswith("https://")
    assert not values["LAUNCHPAD_OIDC_ISSUER"].endswith("/")
    assert values["LAUNCHPAD_PUBLIC_BASE_URL"].startswith("https://")
    assert Path(values["LAUNCHPAD_OIDC_CA_BUNDLE"]).is_file()
    assert (
        values["LAUNCHPAD_PUBLIC_BASE_URL"] + "/api/auth/oidc/callback"
        == DOCUMENT["redirectUris"][0]
    )
    # every value survives both readers of /etc/launchpad/env: systemd and `. file` in bash
    for value in values.values():
        assert re.fullmatch(r"[A-Za-z0-9._~+/=:\-\[\]]+", value), value


@needs_openssl
def test_a_read_refused_at_first_is_retried(tmp_path, ca_pem):
    out, calls, _ = run(tmp_path, DOCUMENT, ca_pem, "--attempts", "4", fail_first=2)
    assert out.returncode == 0, out.stderr
    assert len(calls) == 4  # two refusals, then the secret, then the parameter


def test_a_read_that_never_succeeds_is_exit_3_and_prints_no_settings(tmp_path):
    out, calls, ca_out = run(tmp_path, DOCUMENT, "", "--attempts", "3", fail_first=99)
    assert out.returncode == 3, (out.stdout, out.stderr)
    assert len(calls) == 3 and out.stdout == ""
    assert SECRET in out.stderr and "AccessDeniedException" in out.stderr
    assert not ca_out.exists()


def test_a_parameter_that_is_not_a_certificate_is_refused(tmp_path):
    out, _, ca_out = run(tmp_path, DOCUMENT, "not a certificate\n")
    assert out.returncode == 4, (out.stdout, out.stderr)
    assert out.stdout == "" and not ca_out.exists()


@needs_openssl
@pytest.mark.parametrize(
    "broken",
    [
        "not json",
        "[]",
        {**DOCUMENT, "issuer": "http://203.0.113.10:8443/idp/realms/platform"},  # not https
        {**DOCUMENT, "issuer": "https://203.0.113.10:8443/idp/realms/platform/"},
        {**DOCUMENT, "issuer": "https://x/y\nLAUNCHPAD_AUTH_PASSWORD=owned"},  # a second line
        {**DOCUMENT, "clientId": "launchpad web"},
        {**DOCUMENT, "clientSecret": ""},
        {**DOCUMENT, "clientSecret": "short"},
        {**DOCUMENT, "clientSecret": "has space and $(command) in it"},
        {**DOCUMENT, "clientSecret": None},
        {**DOCUMENT, "redirectUris": []},
        {**DOCUMENT, "redirectUris": ["https://a:1/api/auth/oidc/callback",
                                      "https://b:1/api/auth/oidc/callback"]},
        {**DOCUMENT, "redirectUris": ["http://203.0.113.170:8443/api/auth/oidc/callback"]},
        {**DOCUMENT, "redirectUris": ["https://203.0.113.170:8443/somewhere-else"]},
        {k: v for k, v in DOCUMENT.items() if k != "issuer"},
    ],
)
def test_a_document_that_is_not_usable_is_exit_4_and_prints_nothing(tmp_path, ca_pem, broken):
    out, _, ca_out = run(tmp_path, broken, ca_pem)
    assert out.returncode == 4, (out.stdout, out.stderr)
    assert out.stdout == ""  # never half an env file
    assert not ca_out.exists()
    assert CLIENT_SECRET not in out.stderr
    assert "the credentials document is not usable" in out.stderr


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--secret", SECRET),
        ("--secret", SECRET, "--ca-parameter", CA_PARAMETER, "--region", "cn-northwest-1"),
        ("--secret", SECRET, "--ca-parameter", CA_PARAMETER, "--ca-out", "/tmp/x"),
        ("--attempts", "0"),
        ("--bogus",),
    ],
)
def test_usage_errors_read_nothing(tmp_path, args):
    out, calls, _ = run(tmp_path, DOCUMENT, "", args=args)
    assert out.returncode == 2, (out.stdout, out.stderr)
    assert not calls and out.stdout == ""


# ─── the template and the boot script ──────────────────────────────────────────


def test_the_parameters_only_accept_the_identity_stacks_names():
    parameters = _load()["Parameters"]
    secret = re.compile(parameters["UnifiedSignInSecretName"]["AllowedPattern"])
    for accepted in ("", SECRET, "lp.x_1-prod-idp/login/launchpad-web"):
        assert secret.fullmatch(accepted), accepted
    for refused in (
        "*", "coa3-v3-idp/login/*", "coa3-v3-idp/login/coa-web",
        "coa3-v3-idp/service/launchpad",  # a service identity's credentials
        "coa3-v3-idp/login/launchpad-web-AbCdEf",
        "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:x-idp/login/launchpad-web",
    ):
        assert not secret.fullmatch(refused), refused
    ca = re.compile(parameters["EntryCaCertificateParameter"]["AllowedPattern"])
    for accepted in ("", CA_PARAMETER):
        assert ca.fullmatch(accepted), accepted
    for refused in ("*", "/coa3/v3/entry/*", "coa3/v3/entry/ca-certificate",
                    "/coa3/v3/entry/tls", "/coa3/v3/../x/entry/ca-certificate/extra"):
        assert not ca.fullmatch(refused), refused
    assert parameters["UnifiedSignInSecretName"]["Default"] == ""
    assert parameters["EntryCaCertificateParameter"]["Default"] == ""


def test_the_instance_role_reads_that_secret_and_that_parameter_only_when_named():
    template = _load()
    assert template["Conditions"]["UseUnifiedSignIn"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "UnifiedSignInSecretName"}, ""]}]
    }
    policy = template["Resources"]["UnifiedSignInRead"]
    assert policy["Type"] == "AWS::IAM::Policy"
    assert policy["Condition"] == "UseUnifiedSignIn"
    assert policy["Properties"]["Roles"] == [{"Ref": "InstanceRole"}]
    statements = {s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert set(statements) == {"ReadLoginClientCredentials", "ReadEntryCaCertificate"}
    credentials = statements["ReadLoginClientCredentials"]
    assert credentials["Action"] == "secretsmanager:GetSecretValue"
    assert credentials["Resource"] == [{
        "Fn::Sub": "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}"
                   ":secret:${UnifiedSignInSecretName}-??????"
    }]
    ca = statements["ReadEntryCaCertificate"]
    assert ca["Action"] == "ssm:GetParameter"
    assert ca["Resource"] == [{
        "Fn::Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}"
                   ":parameter${EntryCaCertificateParameter}"  # the name starts with "/"
    }]


def test_unified_sign_in_needs_the_ca_and_https():
    rule = _load()["Rules"]["UnifiedSignInNeedsTheEntryCa"]
    assert rule["RuleCondition"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "UnifiedSignInSecretName"}, ""]}]
    }
    asserts = [a["Assert"] for a in rule["Assertions"]]
    assert {"Fn::Not": [{"Fn::Equals": [{"Ref": "EntryCaCertificateParameter"}, ""]}]} in asserts
    assert {"Fn::Equals": [{"Ref": "TlsMode"}, "selfsigned"]} in asserts


def test_the_stub_hands_both_names_to_the_body():
    stub = _user_data_text()
    block = _bootstrap_env_block(stub)
    for key, parameter in (
        ("LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET", "UnifiedSignInSecretName"),
        ("LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER", "EntryCaCertificateParameter"),
    ):
        assert f"printf '{key}=%q\\n' \"${{{parameter}}}\"" in stub
        assert any(f"{key}=" in line for line in block)
        assert f': "${{{key}?}}"' in _script_text()  # may be empty


def test_the_helpers_output_goes_into_the_root_only_env_file_and_nowhere_else():
    body = _script_text()
    start = body.index('if [ -n "$LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET" ]; then')
    end = body.index("} > /etc/launchpad/env")
    block = body[start:end]
    assert 'unified-signin-env.sh" \\' in block
    assert '--secret "$LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET"' in block
    assert '--ca-parameter "$LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER"' in block
    assert "--ca-out /etc/ssl/launchpad-entry-ca.pem --attempts 12" in block
    # inside the braces whose stdout is the env file; no pipe, no tee, no capture
    assert "|" not in block.replace("||", "") and "$(bash" not in block and "tee" not in block
    # after the default public address, so the registered origin replaces it (last line wins)
    default = body.index("printf 'LAUNCHPAD_PUBLIC_BASE_URL=%s://%s:%s\\n'")
    assert default < start
    # the file is tightened right after
    after = body[end:].removeprefix("} > /etc/launchpad/env\n")
    assert after.startswith("chmod 0600 /etc/launchpad/env")
    # the client secret never becomes a variable of the boot script
    assert "LAUNCHPAD_OIDC_CLIENT_SECRET" not in body


# ─── the identity provider's back-channel call must reach the console ──────────


def _nlb_template() -> dict:
    import yaml
    from test_ec2_template import _CfnLoader

    path = SCRIPT.with_name("launchpad-console-nlb.yaml")
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_CfnLoader)


@pytest.mark.parametrize("template", [_load, _nlb_template], ids=["host", "nlb"])
def test_the_provider_egress_address_is_an_explicit_parameter_without_a_value(template):
    parameter = template()["Parameters"]["IdentityProviderCidr"]
    assert parameter["Default"] == ""  # no built-in address: it is the other deployment's
    pattern = re.compile(parameter["AllowedPattern"])
    for accepted in ("", "203.0.113.9/32", "198.51.100.0/24"):
        assert pattern.fullmatch(accepted), accepted
    for refused in ("0.0.0.0/0", "203.0.113.9", "203.0.113.9/33", "a/32", "1.2.3.4/32,5.6.7.8/32"):
        assert not pattern.fullmatch(refused), refused


def test_the_host_admits_the_provider_on_the_console_port_only_when_named():
    template = _load()
    assert template["Conditions"]["HasIdentityProviderCidr"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "IdentityProviderCidr"}, ""]}]
    }
    rule = template["Resources"]["IdentityProviderIngress"]
    assert rule["Type"] == "AWS::EC2::SecurityGroupIngress"
    assert rule["Condition"] == "HasIdentityProviderCidr"
    properties = rule["Properties"]
    assert properties["GroupId"] == {"Ref": "ConsoleSecurityGroup"}
    assert properties["CidrIp"] == {"Ref": "IdentityProviderCidr"}
    assert properties["IpProtocol"] == "tcp"
    assert properties["FromPort"] == properties["ToPort"] == {"Ref": "ConsolePort"}
    # the group's own rule is untouched: AllowedCidr, nothing else
    [own] = template["Resources"]["ConsoleSecurityGroup"]["Properties"]["SecurityGroupIngress"]
    assert own["CidrIp"] == {"Ref": "AllowedCidr"}


def test_an_allowlisted_nlb_admits_the_provider_too():
    template = _nlb_template()
    assert template["Conditions"]["AllowlistedIdentityProvider"] == {"Fn::And": [
        {"Fn::Condition": "Allowlist"},  # the test loader's spelling of !Condition
        {"Fn::Not": [{"Fn::Equals": [{"Ref": "IdentityProviderCidr"}, ""]}]},
    ]}
    rule = template["Resources"]["NlbIngressIdentityProvider"]
    assert rule["Condition"] == "AllowlistedIdentityProvider"
    properties = rule["Properties"]
    assert properties["GroupId"] == {"Ref": "NlbSecurityGroup"}
    assert properties["CidrIp"] == {"Ref": "IdentityProviderCidr"}
    assert properties["FromPort"] == properties["ToPort"] == {"Ref": "ListenerPort"}
