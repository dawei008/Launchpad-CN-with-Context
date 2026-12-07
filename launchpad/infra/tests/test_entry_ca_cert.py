"""infra/ec2/entry-ca-cert.sh and `refresh_entry_ca` (infra/ec2/entry-tls-refresh.sh): when the
entry CA is replaced, the copy of its certificate on the console host follows.

A copy written at first boot and never again would not do: after a CA change the
backend's calls to the identity provider and nginx's check of the COA entry would
fail on a certificate the host does not trust.

Hermetic — real openssl into a tmp dir, and fakes of `aws`, `nginx` and `systemctl` on PATH
that record their calls; no AWS.
"""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from test_ec2_template import _script_text

EC2 = Path(__file__).resolve().parents[1] / "ec2"
SCRIPT = EC2 / "entry-ca-cert.sh"
REFRESH_LIB = EC2 / "entry-tls-refresh.sh"
PARAMETER = "/coa3/v3/entry/ca-certificate"
SECRET = "coa3-v3-entry/launchpad-tls"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")

# stands in for the AWS CLI: records the call; answers the parameter and the secret from files
FAKE_AWS = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$FAKE_CALLS"
case "$1 $2" in
  "ssm get-parameter")
    if [ -n "${FAKE_SSM_FAIL:-}" ]; then
      echo "An error occurred (AccessDeniedException) when calling the GetParameter operation" >&2
      exit 254
    fi
    cat "$FAKE_PARAMETER" ;;
  "secretsmanager get-secret-value") cat "$FAKE_SECRET" ;;
  *) echo "unexpected call: $*" >&2; exit 97 ;;
esac
"""
FAKE_TOOL = """#!/usr/bin/env bash
printf '{tool} %s\\n' "$*" >>"$FAKE_CALLS"
[ "{tool} $1" = "nginx -t" ] && [ -n "${{FAKE_NGINX_BROKEN:-}}" ] && exit 1
exit 0
"""


def _openssl(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


def _ca(root: Path, name: str) -> str:
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", f"{name}.key", cwd=root)
    _openssl("req", "-x509", "-new", "-key", f"{name}.key", "-days", "3", "-subj", f"/CN={name}",
             "-addext", "basicConstraints=critical,CA:TRUE", "-out", f"{name}.pem", cwd=root)
    return (root / f"{name}.pem").read_text(encoding="utf-8")


def _leaf(root: Path, name: str, ca: str) -> tuple[str, str]:
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", f"{name}.key", cwd=root)
    _openssl("req", "-new", "-key", f"{name}.key", "-subj", "/CN=203.0.113.170",
             "-out", f"{name}.csr", cwd=root)
    (root / f"{name}.ext").write_text(
        "subjectAltName=IP:203.0.113.170\nbasicConstraints=CA:FALSE\n", encoding="utf-8")
    _openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key",
             "-CAcreateserial", "-days", "3", "-extfile", f"{name}.ext", "-out", f"{name}.pem",
             cwd=root)
    return ((root / f"{name}.pem").read_text(encoding="utf-8"),
            (root / f"{name}.key").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> dict[str, str]:
    """The CA of before and the one that replaces it, and the console's certificate as each
    of them issued it."""
    root = tmp_path_factory.mktemp("ca-pki")
    old_ca, new_ca = _ca(root, "old-ca"), _ca(root, "new-ca")
    old_cert, old_key = _leaf(root, "old-server", "old-ca")
    new_cert, new_key = _leaf(root, "new-server", "new-ca")
    return {"old_ca": old_ca, "new_ca": new_ca, "old_cert": old_cert, "old_key": old_key,
            "new_cert": new_cert, "new_key": new_key}


class Host:
    """A console host as far as these scripts see it: the CA copy, nginx's certificate
    directory, the service env file, and the fakes on PATH."""

    def __init__(self, root: Path, *, ca: str | None, cert: str | None = None,
                 key: str = "the key\n"):
        self.root = root
        self.ca_file = root / "ssl" / "launchpad-entry-ca.pem"
        self.ca_file.parent.mkdir()
        if ca is not None:
            self.ca_file.write_text(ca, encoding="utf-8")
        self.tls = root / "tls"
        self.tls.mkdir(mode=0o700)
        if cert is not None:
            (self.tls / "cert.pem").write_text(cert, encoding="utf-8")
            (self.tls / "key.pem").write_text(key, encoding="utf-8")
        self.env_file = root / "env"
        self.calls = root / "calls.log"
        self.calls.write_text("", encoding="utf-8")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "aws").write_text(FAKE_AWS, encoding="utf-8")
        for tool in ("nginx", "systemctl"):
            (bin_dir / tool).write_text(FAKE_TOOL.format(tool=tool), encoding="utf-8")
        for tool in bin_dir.iterdir():
            tool.chmod(0o755)
        self.environment = {
            **os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_CALLS": str(self.calls), "FAKE_PARAMETER": str(root / "parameter"),
            "FAKE_SECRET": str(root / "secret.json")}

    def publish(self, ca: str, cert: str | None = None, key: str | None = None) -> None:
        """What the identity stack holds now: the CA's parameter and the console's secret."""
        (self.root / "parameter").write_text(ca, encoding="utf-8")
        if cert is not None:
            (self.root / "secret.json").write_text(
                json.dumps({"certificate": cert, "privateKey": key}), encoding="utf-8")

    def seen(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines()

    def script(self, *extra: str, served: bool = True, **env: str):
        args = ["--parameter", PARAMETER, "--region", "cn-northwest-1",
                "--out", str(self.ca_file)]
        if served:
            args += ["--served-cert", str(self.tls / "cert.pem")]
        return subprocess.run(["bash", str(SCRIPT), *args, *extra], capture_output=True,
                              text=True, env={**self.environment, **env})

    def update(self, boot_env: str | None, call: str = "ca", hook: str = "", **env: str):
        """What scripts/host-update.sh step 12a does: source the library, then the
        certificate (`both`) and the CA — or the CA alone."""
        if boot_env is not None:
            self.env_file.write_text(boot_env, encoding="utf-8")
        certificate = f'refresh_entry_tls_cert "{self.env_file}" "{self.tls}" {hook}; '
        authority = f'refresh_entry_ca "{self.env_file}" "{self.ca_file}" "{self.tls}" {hook}'
        body = {"ca": authority, "both": certificate + authority,
                "reversed": authority + "; " + certificate.rstrip("; ")}[call]
        return subprocess.run(
            ["bash", "-c", f'set -euo pipefail; . "{REFRESH_LIB}"; {body}'],
            capture_output=True, text=True, env={**self.environment, **env})


BOOT_ENV = (f"LAUNCHPAD_REGION=cn-northwest-1\nLAUNCHPAD_CONSOLE_TLS_SECRET={SECRET}\n"
            "LAUNCHPAD_OIDC_CA_BUNDLE=/etc/ssl/launchpad-entry-ca.pem\n"
            f"LAUNCHPAD_ENTRY_CA_PARAMETER={PARAMETER}\n")


def _verifies(ca_file: Path, cert_file: Path) -> bool:
    return subprocess.run(["openssl", "verify", "-CAfile", str(ca_file), str(cert_file)],
                          capture_output=True).returncode == 0


# ─── the script ────────────────────────────────────────────────────────────────


def test_scripts_parse_are_executable_and_shellcheck_clean():
    for script in (SCRIPT, REFRESH_LIB):
        subprocess.run(["bash", "-n", str(script)], check=True)
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    if shutil.which("shellcheck"):
        subprocess.run(["shellcheck", "-S", "warning", str(SCRIPT), str(REFRESH_LIB)],
                       check=True)


def test_a_replaced_ca_replaces_the_copy_once_the_console_serves_its_certificate(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["new_cert"])
    host.publish(pki["new_ca"])
    out = host.script()
    assert out.returncode == 0, out.stderr
    assert host.ca_file.read_text(encoding="utf-8") == pki["new_ca"]
    assert stat.S_IMODE(host.ca_file.stat().st_mode) == 0o644
    assert sorted(p.name for p in host.ca_file.parent.iterdir()) == ["launchpad-entry-ca.pem"]
    assert host.seen() == [f"ssm get-parameter --name {PARAMETER} --query Parameter.Value "
                           "--output text --region cn-northwest-1"]
    assert "wrote" in out.stdout and "CN = new-ca" in out.stdout.replace("CN=", "CN = ")


def test_an_unchanged_ca_touches_nothing(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["old_cert"])
    host.publish(pki["old_ca"])
    before = host.ca_file.stat()
    out = host.script()
    assert out.returncode == 0, out.stderr
    assert "is current" in out.stdout and "wrote" not in out.stdout
    after = host.ca_file.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_host_without_a_copy_gets_one(tmp_path, pki):
    host = Host(tmp_path, ca=None, cert=pki["old_cert"])
    host.publish(pki["old_ca"])
    assert host.script().returncode == 0
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]


def test_a_ca_that_did_not_issue_the_served_certificate_is_not_installed(tmp_path, pki):
    """The parameter already holds the new CA, the console still serves the old one's
    certificate: replacing the copy now would leave the host trusting a CA nothing it
    talks to presents yet."""
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["old_cert"])
    host.publish(pki["new_ca"])
    out = host.script()
    assert out.returncode == 5
    assert "was not issued by the CA" in out.stderr and "kept" in out.stderr
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]
    assert sorted(p.name for p in host.ca_file.parent.iterdir()) == ["launchpad-entry-ca.pem"]
    # no served certificate at all is no proof either
    (host.tls / "cert.pem").unlink()
    assert host.script().returncode == 5
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]


def test_a_host_that_serves_its_own_certificate_has_nothing_to_compare_with(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"], cert="a self-signed certificate\n")
    host.publish(pki["new_ca"])
    assert host.script(served=False).returncode == 0
    assert host.ca_file.read_text(encoding="utf-8") == pki["new_ca"]


@pytest.mark.parametrize("value", ["", "not a certificate\n", "leaf"])
def test_a_value_that_is_not_a_ca_certificate_is_refused_and_the_copy_kept(tmp_path, pki, value):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["new_cert"])
    host.publish(pki["new_cert"] if value == "leaf" else value)   # a server's certificate
    out = host.script(served=False)
    assert out.returncode == 4 and "is not a CA certificate" in out.stderr
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]


def test_a_parameter_that_cannot_be_read_is_its_own_exit_code(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["new_cert"])
    host.publish(pki["new_ca"])
    out = host.script(FAKE_SSM_FAIL="1")
    assert out.returncode == 3
    assert f"cannot read parameter {PARAMETER}" in out.stderr and "AccessDenied" in out.stderr
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]


@pytest.mark.parametrize("args", [
    ("--region", "cn-northwest-1"), ("--parameter", PARAMETER), ("--parameter",),
    ("--parameter", PARAMETER, "--region", "cn-northwest-1", "--bogus"),
])
def test_usage_errors_touch_nothing(tmp_path, pki, args):
    host = Host(tmp_path, ca=pki["old_ca"])
    out = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                         env=host.environment)
    assert out.returncode == 2 and host.seen() == []


# ─── host-update step 12a ──────────────────────────────────────────────────────


def test_after_a_ca_change_the_copy_and_the_certificate_change_together(tmp_path, pki):
    """The whole of step 12a on a host whose CA was replaced: the certificate the new CA
    issued is fetched first, the CA's copy follows, nginx is reloaded for each — and what
    the host then serves verifies against what it then trusts."""
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["old_cert"], key=pki["old_key"])
    host.publish(pki["new_ca"], pki["new_cert"], pki["new_key"])
    assert _verifies(host.ca_file, host.tls / "cert.pem")
    out = host.update(BOOT_ENV, "both")
    assert out.returncode == 0, out.stderr
    assert "certificate renewed" in out.stdout and "entry CA replaced" in out.stdout
    assert "WARNING" not in out.stdout
    assert host.ca_file.read_text(encoding="utf-8") == pki["new_ca"]
    assert (host.tls / "cert.pem").read_text(encoding="utf-8") == pki["new_cert"]
    assert _verifies(host.ca_file, host.tls / "cert.pem")
    assert [call.split(" --")[0] for call in host.seen()] == [
        "secretsmanager get-secret-value", "nginx -t", "systemctl reload nginx",
        "ssm get-parameter", "nginx -t", "systemctl reload nginx"]
    # a second update finds both current and leaves nginx alone
    host.calls.write_text("", encoding="utf-8")
    out = host.update(BOOT_ENV, "both")
    assert "certificate unchanged" in out.stdout and "entry CA unchanged" in out.stdout
    assert [call.split(" --")[0] for call in host.seen()] == [
        "secretsmanager get-secret-value", "ssm get-parameter"]


def test_the_ca_before_its_certificate_would_not_be_installed(tmp_path, pki):
    """Why the order: asked before the certificate is fetched, the new CA does not match
    what the console serves and the copy is — rightly — kept."""
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["old_cert"], key=pki["old_key"])
    host.publish(pki["new_ca"], pki["new_cert"], pki["new_key"])
    out = host.update(BOOT_ENV, "reversed")
    assert out.returncode == 0, out.stderr
    assert "WARNING: the entry CA could not be refreshed" in out.stdout
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]


def test_a_ca_change_whose_certificate_is_not_there_yet_keeps_the_copy_and_warns(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["old_cert"], key=pki["old_key"])
    host.publish(pki["new_ca"], pki["old_cert"], pki["old_key"])
    out = host.update(BOOT_ENV, "both")
    assert out.returncode == 0, out.stderr   # the update goes on
    assert (f"WARNING: the entry CA could not be refreshed from {PARAMETER} (exit 5)"
            in out.stdout)
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]
    assert not [call for call in host.seen() if call.startswith(("nginx", "systemctl"))]


@pytest.mark.parametrize(("env", "exit_code"), [({"FAKE_SSM_FAIL": "1"}, 3)])
def test_a_failed_read_keeps_the_copy_and_never_fails_the_update(tmp_path, pki, env, exit_code):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["new_cert"])
    host.publish(pki["new_ca"])
    out = host.update(BOOT_ENV, **env)
    assert out.returncode == 0, out.stderr
    assert f"(exit {exit_code})" in out.stdout and "WARNING" in out.stdout
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]
    assert not [call for call in host.seen() if call.startswith(("nginx", "systemctl"))]


@pytest.mark.parametrize(("boot_env", "said"), [
    (None, "no readable"),
    ("LAUNCHPAD_REGION=cn-northwest-1\nLAUNCHPAD_AUTH_USERNAME=admin\n",
     "does not use the entry CA"),
    ("LAUNCHPAD_REGION=cn-northwest-1\nLAUNCHPAD_OIDC_CA_BUNDLE=\n", "does not use the entry CA"),
])
def test_a_host_without_unified_sign_in_is_left_alone_without_a_warning(
        tmp_path, pki, boot_env, said):
    host = Host(tmp_path, ca=None)
    out = host.update(boot_env)
    assert out.returncode == 0, out.stderr
    assert said in out.stdout and "WARNING" not in out.stdout
    assert host.seen() == [] and not host.ca_file.exists()


def test_a_parameter_without_a_region_is_a_warning(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"])
    out = host.update(f"LAUNCHPAD_ENTRY_CA_PARAMETER={PARAMETER}\n")
    assert out.returncode == 0 and "WARNING" in out.stdout and "no LAUNCHPAD_REGION" in out.stdout
    assert host.seen() == []


def test_the_served_certificate_is_compared_only_where_the_entry_issued_it(tmp_path, pki):
    """A unified sign-in host may serve its own self-signed certificate (no
    LAUNCHPAD_CONSOLE_TLS_SECRET): there is nothing of the CA's to compare with."""
    host = Host(tmp_path, ca=pki["old_ca"], cert="a self-signed certificate\n")
    host.publish(pki["new_ca"])
    out = host.update(BOOT_ENV.replace(f"LAUNCHPAD_CONSOLE_TLS_SECRET={SECRET}\n", ""),
                      hook="echo +")
    assert "--served-cert" not in out.stdout and "entry-ca-cert.sh --parameter" in out.stdout
    out = host.update(BOOT_ENV, hook="echo +")
    assert f"--served-cert {host.tls / 'cert.pem'}" in out.stdout
    out = host.update(BOOT_ENV.replace(f"LAUNCHPAD_CONSOLE_TLS_SECRET={SECRET}\n", ""))
    assert "entry CA replaced" in out.stdout
    assert host.ca_file.read_text(encoding="utf-8") == pki["new_ca"]


def test_under_a_dry_run_hook_nothing_is_fetched_replaced_or_reloaded(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["new_cert"])
    host.publish(pki["new_ca"])
    out = host.update(BOOT_ENV, hook="echo +")
    assert out.returncode == 0, out.stderr
    assert (f"entry-ca-cert.sh --parameter {PARAMETER} --region cn-northwest-1 "
            f"--out {host.ca_file}") in out.stdout
    assert host.seen() == [] and "nginx not reloaded" in out.stdout
    assert host.ca_file.read_text(encoding="utf-8") == pki["old_ca"]


def test_a_configuration_nginx_rejects_is_not_loaded(tmp_path, pki):
    host = Host(tmp_path, ca=pki["old_ca"], cert=pki["new_cert"])
    host.publish(pki["new_ca"])
    out = host.update(BOOT_ENV, FAKE_NGINX_BROKEN="1")
    assert out.returncode == 0, out.stderr
    assert "WARNING: nginx -t fails with the new entry CA; nginx not reloaded" in out.stdout
    assert host.seen()[1:] == ["nginx -t"]


# ─── first boot leaves the name where the update looks for it ──────────────────


def test_first_boot_records_the_parameter_name_with_the_sign_in_settings():
    body = _script_text()
    sign_in = body.index('if [ -n "$LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET" ]; then')
    helper = body.index('--ca-parameter "$LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER"')
    line = body.index(
        "printf 'LAUNCHPAD_ENTRY_CA_PARAMETER=%s\\n' \"$LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER\"")
    assert sign_in < helper < line < body.index("} > /etc/launchpad/env")
    # inside the sign-in block: a host without unified sign-in gets no such line
    assert body[helper:line].count("\n  fi\n") == 0
    # the key the update reads is the key first boot writes
    assert "'^LAUNCHPAD_ENTRY_CA_PARAMETER='" in REFRESH_LIB.read_text(encoding="utf-8")
