"""scripts/rotate-admin-password.sh, run for real against fakes: the built-in
administrator's password is re-read from its SSM parameter, checked, swapped into the env
file, and the rotation proven — or nothing changes.

`unshare -r` gives the script uid 0 in an unprivileged user namespace (as in
test_host_update_real_run.py); `aws`, `systemctl` and `curl` are fakes. The fake backend
"runs" on whatever password the env file held at its last restart.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from app.core.config import BUILTIN_ADMIN_USERNAME, admin_password_problem

SCRIPT = Path(__file__).parents[2] / "scripts" / "rotate-admin-password.sh"
OLD = "old-Password-0123456789-abc"
NEW = "new-Password-9876543210-xyz"


def _userns_available() -> bool:
    if shutil.which("unshare") is None:
        return False
    probe = subprocess.run(["unshare", "-r", "id", "-u"], capture_output=True, text=True)
    return probe.returncode == 0 and probe.stdout.strip() == "0"


pytestmark = pytest.mark.skipif(
    not _userns_available(), reason="`unshare -r` is not available here; the script needs uid 0",
)

FAKES = {
    "aws": """
[ -z "${FAKE_AWS_FAIL:-}" ] || { echo "AccessDenied" >&2; exit 254; }
cat "$FAKE_DIR/parameter"
""",
    # a restart is when the backend reads the env file
    "systemctl": """
if [ "$1" = restart ]; then
  grep '^LAUNCHPAD_AUTH_PASSWORD=' "$LAUNCHPAD_ENV_FILE" | cut -d= -f2- > "$FAKE_DIR/running"
fi
""",
    "curl": """
running="$(cat "$FAKE_DIR/running")"
case "$*" in
  */api/health*)
    # the backend refuses to start on a password in the unhealthy list
    if grep -qxF "$running" "$FAKE_DIR/unhealthy" 2>/dev/null; then exit 22; fi ;;
  */api/auth/login*)
    sent="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["password"])')"
    if [ "$sent" = "$running" ]; then printf 200; else printf 401; fi ;;
esac
""",
}


class Host:
    def __init__(self, tmp: Path):
        self.dir = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.log = tmp / "calls"
        self.log.write_text("")
        for name, body in FAKES.items():
            path = self.bin / name
            path.write_text(f'#!/bin/bash\necho "{name} $*" >> "{self.log}"\n{body}')
            path.chmod(0o755)
        self.env_file = tmp / "env"
        self.env_file.write_text(
            "LAUNCHPAD_RUN_MODE=prod\nLAUNCHPAD_ENV_NAME=v3\nLAUNCHPAD_REGION=cn-northwest-1\n"
            f"LAUNCHPAD_AUTH_USERNAME=local-admin\nLAUNCHPAD_AUTH_PASSWORD={OLD}\n"
            "LAUNCHPAD_PUBLIC_BASE_URL=https://192.0.2.10:8443\n")
        self.env_file.chmod(0o600)
        self.bootstrap_env = tmp / "bootstrap.env"
        self.bootstrap_env.write_text(
            "LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER=launchpad-console-password-v3\n")
        (tmp / "running").write_text(OLD + "\n")
        self.parameter(NEW)

    def parameter(self, value: str) -> None:
        (self.dir / "parameter").write_text(value + "\n")

    def run(self, *flags: str, **env: str) -> subprocess.CompletedProcess:
        self.log.write_text("")
        return subprocess.run(
            ["unshare", "-r", "bash", str(SCRIPT), *flags], capture_output=True, text=True,
            env={
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "FAKE_DIR": str(self.dir),
                "LAUNCHPAD_ENV_FILE": str(self.env_file),
                "LAUNCHPAD_BOOTSTRAP_ENV": str(self.bootstrap_env),
                "LAUNCHPAD_HEALTH_TIMEOUT": "1", **env,
            },
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def password(self) -> str:
        [line] = [row for row in self.env_file.read_text().splitlines()
                  if row.startswith("LAUNCHPAD_AUTH_PASSWORD=")]
        return line.split("=", 1)[1]


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_the_new_password_replaces_the_old_and_the_rotation_is_proven(host):
    before = host.env_file.read_text()
    out = host.run()
    assert out.returncode == 0, out.stderr + out.stdout
    # exactly the one line changed; the file is still root's alone
    assert host.env_file.read_text() == before.replace(OLD, NEW)
    assert stat.S_IMODE(host.env_file.stat().st_mode) == 0o600
    calls = host.calls()
    assert calls[0] == (
        "aws ssm get-parameter --name launchpad-console-password-v3 --with-decryption "
        "--query Parameter.Value --output text --region cn-northwest-1"
    )
    assert calls.count("systemctl restart launchpad-backend") == 1
    assert "rotated: the new password signs in (200), the old one is refused (401)" in out.stdout
    assert "administrator session opened with the old password ended" in out.stdout
    # the copy holding the old password is gone, and no temporary file is left
    assert sorted(p.name for p in host.dir.iterdir() if p.name.startswith("env")) == ["env"]
    # neither password was ever an argument of a process, or printed
    everything = host.log.read_text() + out.stdout + out.stderr
    assert OLD not in everything and NEW not in everything


def test_the_same_password_is_not_a_rotation(host):
    host.parameter(OLD)
    out = host.run()
    assert out.returncode == 0 and "nothing to rotate" in out.stdout
    assert not any(call.startswith("systemctl") for call in host.calls())


@pytest.mark.parametrize("candidate", [
    "short-Password-1", "aaaaaaaaaaaaaaaaaaaaaaaa", "abababababababababababab",
    "abcdefghijklmnopqrstuvwxyz", "0123456789012345678901234",
    "the-Local-Admin-account-password-1",  # built around the administrator's name: refused
    "the-Admin-account-password-1",  # `admin` is not the administrator's name
    "x" * 19 + "Y", "Tr0ub4dor&3-correct-horse-battery",
])
def test_the_rule_is_the_backends_and_a_refused_password_changes_nothing(host, candidate):
    """The script's check and app.core.config.admin_password_problem say the same thing for
    every sample: nothing is written and nothing restarted unless the backend would start."""
    host.parameter(candidate)
    before = host.env_file.read_text()
    out = host.run()
    problem = admin_password_problem(candidate, BUILTIN_ADMIN_USERNAME)
    if problem is None:
        assert out.returncode == 0, out.stderr
        assert host.password() == candidate
    else:
        assert out.returncode == 1
        assert f"is refused: {problem}" in out.stderr
        assert host.env_file.read_text() == before
        assert not any(call.startswith("systemctl") for call in host.calls())
    assert candidate not in out.stdout + out.stderr + host.log.read_text()


def test_a_backend_that_does_not_come_back_gets_its_previous_password(host):
    (host.dir / "unhealthy").write_text(NEW + "\n")
    before = host.env_file.read_text()
    out = host.run()
    assert out.returncode == 1
    assert "the previous password is in force again" in out.stderr
    assert host.env_file.read_text() == before
    assert host.calls().count("systemctl restart launchpad-backend") == 2
    assert (host.dir / "running").read_text().strip() == OLD
    assert sorted(p.name for p in host.dir.iterdir() if p.name.startswith("env")) == ["env"]


def test_a_dry_run_reads_and_checks_but_changes_nothing(host):
    before = host.env_file.read_text()
    out = host.run("--dry-run")
    assert out.returncode == 0 and "a real run would rewrite" in out.stdout
    assert host.env_file.read_text() == before
    assert [call.split()[0] for call in host.calls()] == ["aws"]


def test_an_unreadable_parameter_or_a_host_without_a_name_stops_first(host):
    out = host.run(FAKE_AWS_FAIL="1")
    assert out.returncode == 1 and "could not be read with the instance role" in out.stderr
    host.bootstrap_env.write_text("")
    out = host.run()
    assert out.returncode == 1 and "pass --parameter" in out.stderr and host.calls() == []
    out = host.run("--parameter", "launchpad-console-password-v3")
    assert out.returncode == 0, out.stderr
    assert host.password() == NEW


@pytest.mark.parametrize("name", ["", "default", "kb", "production"])
def test_a_frozen_or_missing_environment_name_is_refused_before_any_call(host, name):
    host.env_file.write_text(host.env_file.read_text().replace(
        "LAUNCHPAD_ENV_NAME=v3", f"LAUNCHPAD_ENV_NAME={name}"))
    out = host.run()
    assert out.returncode == 1 and "LAUNCHPAD_ENV_NAME" in out.stderr
    assert host.calls() == [] and host.password() == OLD


def test_the_script_is_shellcheck_clean():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    if shutil.which("shellcheck"):
        subprocess.run(["shellcheck", "-S", "warning", str(SCRIPT)], check=True)
