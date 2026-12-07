"""infra/ec2/entry-tls-cert.sh: the console's certificate from the CA it shares with the
identity provider's entry, read from Secrets Manager with the instance role.

Hermetic — real openssl into a tmp dir, and a fake `aws` on PATH that answers the one call
the script makes from a file; nothing is committed, no AWS. Also the template side: the
parameter, the single-secret read permission and the boot script's choice of certificate.
"""

import json
import os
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

SCRIPT = Path(__file__).resolve().parents[1] / "ec2" / "entry-tls-cert.sh"
SECRET = "coa3-v3-entry/launchpad-tls"

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")

FAKE_AWS = """#!/usr/bin/env bash
# stands in for the AWS CLI: records the call, answers the secret from a file
printf '%s\\n' "$*" >>"$FAKE_AWS_CALLS"
[ "$1 $2" = "secretsmanager get-secret-value" ] || { echo "unexpected call: $*" >&2; exit 97; }
if [ -n "${FAKE_AWS_FAIL:-}" ]; then
  echo "An error occurred (AccessDeniedException) when calling the GetSecretValue operation" >&2
  exit 254
fi
cat "$FAKE_AWS_SECRET"
"""


def _openssl(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> dict[str, str]:
    """A CA and a server certificate it issued for an IP address, as the entry's CA does
    (EC P-256 keys), plus an unrelated key."""
    root = tmp_path_factory.mktemp("pki")
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", "ca.key", cwd=root)
    _openssl("req", "-x509", "-new", "-key", "ca.key", "-days", "3", "-subj", "/CN=test entry CA",
             "-out", "ca.pem", cwd=root)
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", "server.key", cwd=root)
    _openssl("req", "-new", "-key", "server.key", "-subj", "/CN=203.0.113.170", "-out",
             "server.csr", cwd=root)
    (root / "server.ext").write_text("subjectAltName=IP:203.0.113.170\n", encoding="utf-8")
    _openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
             "-CAcreateserial", "-days", "3", "-extfile", "server.ext", "-out", "server.pem",
             cwd=root)
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", "other.key", cwd=root)
    return {
        "certificate": (root / "server.pem").read_text(encoding="utf-8"),
        "privateKey": (root / "server.key").read_text(encoding="utf-8"),
        "otherKey": (root / "other.key").read_text(encoding="utf-8"),
    }


def run(tmp_path: Path, secret_value: str, *args: str, fail: bool = False):
    """Run the script with the fake CLI answering `secret_value`; returns (process, calls)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "aws"
    fake.write_text(FAKE_AWS, encoding="utf-8")
    fake.chmod(0o755)
    (tmp_path / "secret.json").write_text(secret_value, encoding="utf-8")
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_AWS_SECRET": str(tmp_path / "secret.json"),
        "FAKE_AWS_CALLS": str(calls),
    }
    if fail:
        env["FAKE_AWS_FAIL"] = "1"
    out = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env)
    return out, calls.read_text(encoding="utf-8").splitlines()


def _args(tmp_path: Path) -> tuple[str, ...]:
    return ("--secret", SECRET, "--region", "cn-northwest-1", "--out-dir", str(tmp_path / "tls"))


def test_script_parses_is_executable_and_shellcheck_clean():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    subprocess.run(["shellcheck", "-S", "warning", str(SCRIPT)], check=True)


@needs_openssl
def test_installs_the_pair_with_tight_modes_and_prints_nothing_of_the_key(tmp_path, pki):
    value = json.dumps({"certificate": pki["certificate"], "privateKey": pki["privateKey"]})
    out, calls = run(tmp_path, value, *_args(tmp_path))
    assert out.returncode == 0, out.stderr
    tls = tmp_path / "tls"
    assert (tls.stat().st_mode & 0o777) == 0o700
    assert ((tls / "key.pem").stat().st_mode & 0o777) == 0o600
    assert ((tls / "cert.pem").stat().st_mode & 0o777) == 0o644
    assert sorted(p.name for p in tls.iterdir()) == ["cert.pem", "key.pem"]  # no temp files
    assert (tls / "cert.pem").read_text(encoding="utf-8") == pki["certificate"]
    assert (tls / "key.pem").read_text(encoding="utf-8") == pki["privateKey"]
    # exactly one call: this secret, this region, the string only
    assert calls == [
        f"secretsmanager get-secret-value --secret-id {SECRET} --region cn-northwest-1 "
        "--query SecretString --output text"
    ]
    printed = out.stdout + out.stderr
    assert "PRIVATE KEY" not in printed and "BEGIN CERTIFICATE" not in printed
    assert "test entry CA" in out.stdout  # who issued it is what the operator wants to see


@needs_openssl
def test_a_renewed_certificate_replaces_the_previous_pair(tmp_path, pki):
    tls = tmp_path / "tls"
    tls.mkdir(mode=0o700)
    (tls / "cert.pem").write_text("old certificate\n", encoding="utf-8")
    (tls / "key.pem").write_text("old key\n", encoding="utf-8")
    value = json.dumps({"certificate": pki["certificate"], "privateKey": pki["privateKey"]})
    out, _ = run(tmp_path, value, *_args(tmp_path))
    assert out.returncode == 0, out.stderr
    assert (tls / "cert.pem").read_text(encoding="utf-8") == pki["certificate"]


def _assert_previous_pair_untouched(tmp_path: Path) -> None:
    tls = tmp_path / "tls"
    assert (tls / "cert.pem").read_text(encoding="utf-8") == "old certificate\n"
    assert (tls / "key.pem").read_text(encoding="utf-8") == "old key\n"
    assert sorted(p.name for p in tls.iterdir()) == ["cert.pem", "key.pem"]


def _previous_pair(tmp_path: Path) -> None:
    tls = tmp_path / "tls"
    tls.mkdir(mode=0o700)
    (tls / "cert.pem").write_text("old certificate\n", encoding="utf-8")
    (tls / "key.pem").write_text("old key\n", encoding="utf-8")


@needs_openssl
def test_a_key_that_is_not_the_certificates_is_refused_and_nothing_is_replaced(tmp_path, pki):
    _previous_pair(tmp_path)
    value = json.dumps({"certificate": pki["certificate"], "privateKey": pki["otherKey"]})
    out, _ = run(tmp_path, value, *_args(tmp_path))
    assert out.returncode == 4, (out.stdout, out.stderr)
    assert "does not belong to its certificate" in out.stderr
    _assert_previous_pair_untouched(tmp_path)


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        "[]",
        json.dumps({"certificate": "x"}),
        json.dumps({"certificate": "plain text", "privateKey": "plain text"}),
        json.dumps({"certificate": 1, "privateKey": 2}),
        # the right PEM markers under the wrong key names (the second marker is assembled
        # from two halves: this file holds no key block)
        json.dumps({"cert": "-----BEGIN CERTIFICATE-----",
                    "key": "-----BEGIN " + "PRIVATE KEY-----"}),
    ],
)
def test_a_secret_of_another_shape_is_refused_and_nothing_is_replaced(tmp_path, value):
    _previous_pair(tmp_path)
    out, _ = run(tmp_path, value, *_args(tmp_path))
    assert out.returncode == 4, (out.stdout, out.stderr)
    assert value not in out.stderr and value not in out.stdout  # the value is never echoed
    _assert_previous_pair_untouched(tmp_path)


def test_a_secret_that_cannot_be_read_is_its_own_exit_code(tmp_path):
    """Exit 3 is what the boot script retries (the permission may not have propagated)."""
    _previous_pair(tmp_path)
    out, _ = run(tmp_path, "{}", *_args(tmp_path), fail=True)
    assert out.returncode == 3, (out.stdout, out.stderr)
    assert SECRET in out.stderr and "AccessDeniedException" in out.stderr
    _assert_previous_pair_untouched(tmp_path)


@pytest.mark.parametrize(
    "args",
    [(), ("--secret", SECRET), ("--region", "cn-northwest-1"), ("--secret",), ("--bogus",)],
)
def test_usage_errors_touch_nothing(tmp_path, args):
    out, calls = run(tmp_path, "{}", *args, "--out-dir", str(tmp_path / "tls"))
    assert out.returncode == 2, (out.stdout, out.stderr)
    assert "entry-tls-cert:" in out.stderr
    assert not calls and not (tmp_path / "tls").exists()


# ─── picking up a renewal (host-update step 12a) ───────────────────────────────

REFRESH_LIB = SCRIPT.with_name("entry-tls-refresh.sh")


def refresh(tmp_path: Path, secret_value: str, *, boot_env: str | None, fail: bool = False,
            hook: str = ""):
    """Source the library and call `refresh_entry_tls_cert` with fake aws / nginx /
    systemctl on PATH; returns (process, the commands the fakes saw)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "aws").write_text(FAKE_AWS, encoding="utf-8")
    for tool in ("nginx", "systemctl"):
        (bin_dir / tool).write_text(
            f'#!/usr/bin/env bash\nprintf \'{tool} %s\\n\' "$*" >>"$FAKE_AWS_CALLS"\n',
            encoding="utf-8")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    (tmp_path / "secret.json").write_text(secret_value, encoding="utf-8")
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    boot = tmp_path / "env"
    if boot_env is not None:
        boot.write_text(boot_env, encoding="utf-8")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "FAKE_AWS_SECRET": str(tmp_path / "secret.json"), "FAKE_AWS_CALLS": str(calls)}
    if fail:
        env["FAKE_AWS_FAIL"] = "1"
    script = (f'set -euo pipefail; . "{REFRESH_LIB}"; '
              f'refresh_entry_tls_cert "{boot}" "{tmp_path / "tls"}" {hook}')
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    return out, calls.read_text(encoding="utf-8").splitlines()


BOOT_ENV = f"LAUNCHPAD_REGION=cn-northwest-1\nLAUNCHPAD_CONSOLE_TLS_SECRET={SECRET}\n"


def test_refresh_library_parses_and_is_shellcheck_clean():
    subprocess.run(["bash", "-n", str(REFRESH_LIB)], check=True)
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    subprocess.run(["shellcheck", "-S", "warning", str(REFRESH_LIB)], check=True)


@needs_openssl
def test_a_renewed_certificate_is_installed_and_nginx_reloaded_once(tmp_path, pki):
    value = json.dumps({"certificate": pki["certificate"], "privateKey": pki["privateKey"]})
    out, calls = refresh(tmp_path, value, boot_env=BOOT_ENV)
    assert out.returncode == 0, out.stderr
    assert "certificate renewed" in out.stdout
    assert (tmp_path / "tls" / "cert.pem").read_text(encoding="utf-8") == pki["certificate"]
    assert calls[1:] == ["nginx -t", "systemctl reload nginx"]  # after the one secret read

    # the same certificate again: read, compared, and nginx is left alone
    out, calls = refresh(tmp_path, value, boot_env=BOOT_ENV)
    assert out.returncode == 0, out.stderr
    assert "certificate unchanged" in out.stdout
    assert len(calls) == 1 and calls[0].startswith("secretsmanager ")
    assert "PRIVATE KEY" not in out.stdout + out.stderr


@pytest.mark.parametrize("boot_env,said", [
    (None, "no readable"),
    ("LAUNCHPAD_REGION=cn-northwest-1\nLAUNCHPAD_AUTH_USERNAME=local-admin\n",
     "own self-signed certificate"),
    (f"LAUNCHPAD_CONSOLE_TLS_SECRET={SECRET}\n", "no LAUNCHPAD_REGION"),
])
def test_a_host_without_an_entry_certificate_is_left_alone(tmp_path, boot_env, said):
    out, calls = refresh(tmp_path, "{}", boot_env=boot_env)
    assert out.returncode == 0, out.stderr
    assert said in out.stdout and not calls and not (tmp_path / "tls").exists()


@needs_openssl
def test_a_failed_refresh_keeps_the_previous_pair_and_never_fails_the_update(tmp_path, pki):
    _previous_pair(tmp_path)
    for value, fail in (("{}", True),  # the secret cannot be read
                        (json.dumps({"certificate": pki["certificate"],
                                     "privateKey": pki["otherKey"]}), False)):  # a bad pair
        out, calls = refresh(tmp_path, value, boot_env=BOOT_ENV, fail=fail)
        assert out.returncode == 0, out.stderr  # the update goes on
        assert "WARNING: the console certificate could not be refreshed" in out.stdout
        assert not [c for c in calls if c.startswith(("nginx", "systemctl"))]
        _assert_previous_pair_untouched(tmp_path)


def test_under_a_dry_run_hook_nothing_is_fetched_or_reloaded(tmp_path):
    out, calls = refresh(tmp_path, "{}", boot_env=BOOT_ENV, hook="echo +")
    assert out.returncode == 0, out.stderr
    assert f"entry-tls-cert.sh --secret {SECRET} --region cn-northwest-1" in out.stdout
    assert not calls and "nginx not reloaded" in out.stdout


# ─── the template and the boot script ──────────────────────────────────────────


def test_the_secret_name_parameter_only_accepts_the_identity_stacks_secret():
    import re

    parameter = _load()["Parameters"]["ConsoleTlsSecretName"]
    assert parameter["Default"] == ""
    pattern = re.compile(parameter["AllowedPattern"])
    for accepted in ("", "coa3-v3-entry/launchpad-tls", "lp.x_1-prod-entry/launchpad-tls"):
        assert pattern.fullmatch(accepted), accepted
    for refused in (
        "*",
        "coa3-v3-entry/*",
        "coa3-v3-entry/tls",  # the entry's own certificate
        "coa3-v3-entry/ca",  # the CA's key
        "coa3-v3-entry/launchpad-tls-AbCdEf",  # an ARN suffix is added by the template
        "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:x-entry/launchpad-tls",
        "x/../y-entry/launchpad-tls",
        " coa3-v3-entry/launchpad-tls",
    ):
        assert not pattern.fullmatch(refused), refused


def test_the_instance_role_may_read_that_one_secret_and_only_when_it_is_named():
    template = _load()
    assert template["Conditions"]["UseEntryCertificate"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "ConsoleTlsSecretName"}, ""]}]
    }
    policy = template["Resources"]["ConsoleTlsCertificateRead"]
    assert policy["Type"] == "AWS::IAM::Policy"
    assert policy["Condition"] == "UseEntryCertificate"
    assert policy["Properties"]["Roles"] == [{"Ref": "InstanceRole"}]
    [statement] = policy["Properties"]["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "secretsmanager:GetSecretValue"  # read, nothing else
    assert statement["Resource"] == [{
        "Fn::Sub": "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}"
                   ":secret:${ConsoleTlsSecretName}-??????"
    }]
    # and the role's own policies grant no read of any secret value
    role = template["Resources"]["InstanceRole"]["Properties"]
    for inline in role["Policies"]:
        for other in inline["PolicyDocument"]["Statement"]:
            actions = other["Action"] if isinstance(other["Action"], list) else [other["Action"]]
            assert not any(
                action in ("secretsmanager:GetSecretValue", "secretsmanager:*", "*")
                for action in actions
            ), other.get("Sid")


def test_a_named_certificate_requires_tls():
    rule = _load()["Rules"]["EntryCertificateNeedsTls"]
    assert rule["RuleCondition"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "ConsoleTlsSecretName"}, ""]}]
    }
    assert rule["Assertions"][0]["Assert"] == {"Fn::Equals": [{"Ref": "TlsMode"}, "selfsigned"]}


def test_the_stub_hands_the_secret_name_to_the_body():
    stub = _user_data_text()
    assert (
        "printf 'LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET=%q\\n' \"${ConsoleTlsSecretName}\"" in stub
    )
    assert any(
        "LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET=" in line for line in _bootstrap_env_block(stub)
    )
    # may be empty: `?`, not `:?`
    assert ': "${LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET?}"' in _script_text()


def test_the_body_installs_the_entry_certificate_when_named_else_its_own():
    body = _script_text()
    named = body.index('if [ -n "$LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET" ]; then')
    own = body.index(
        'tls-cert.sh" --out-dir /etc/nginx/launchpad-tls \\\n      --san "IP:${PUBLIC_IP}"'
    )
    entry = body.index('entry-tls-cert.sh" --out-dir /etc/nginx/launchpad-tls')
    assert named < entry < own
    assert '--secret "$LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET" --region "$LAUNCHPAD_BOOT_REGION"' in body
    # only "could not be read" (3) is retried; a wrong certificate stops the boot
    assert '[ "$tls_rc" -eq 3 ] || break' in body
    assert '[ "$tls_rc" -eq 0 ] || {' in body
    # the secret's value never passes through the boot script itself
    assert "get-secret-value" not in body
    # ... but its NAME goes into the service env file, where host-update looks for renewals
    assert ("printf 'LAUNCHPAD_CONSOLE_TLS_SECRET=%s\\n' \"$LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET\""
            in body)
