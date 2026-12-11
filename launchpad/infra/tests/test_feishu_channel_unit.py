"""The Feishu channel process on the host (`docs/cn/interfaces/deploy.md` §16,
`docs/cn/interfaces/channels.md` §8): what its unit lets it reach.

The process parses what a chat platform sends it, with a third-party SDK. Taking it over
must not be taking the host over: its own user, its two secrets handed over by systemd,
no way to the instance metadata service (the host's role) or the VPC, nothing of the
console's on disk. These tests read the unit files and the scripts beside them line by
line, so a restriction cannot go without one of them failing.
"""

from __future__ import annotations

import ipaddress
import re
import shutil
import subprocess
from pathlib import Path

import pytest

LAUNCHPAD = Path(__file__).resolve().parents[2]
PACKAGING = LAUNCHPAD / "channels" / "feishu" / "packaging"
UNIT = PACKAGING / "launchpad-feishu.service"
SECRET_UNIT = PACKAGING / "launchpad-feishu-secret.service"
FETCH = PACKAGING / "fetch-app-secret"
INSTALL = LAUNCHPAD / "scripts" / "install_feishu_channel.sh"
COMMAND = LAUNCHPAD / "scripts" / "feishu-channel.sh"
BOOTSTRAP = LAUNCHPAD / "infra" / "ec2" / "bootstrap-host.sh"
DATA_VOLUME = LAUNCHPAD / "infra" / "ec2" / "data-volume.sh"


def section(path: Path, name: str) -> dict[str, list[str]]:
    """`{key: [values, in order]}` of one section of a unit file (keys repeat)."""
    out: dict[str, list[str]] = {}
    inside = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("["):
            inside = line == f"[{name}]"
        elif inside and line and not line.startswith("#"):
            key, _, value = line.partition("=")
            out.setdefault(key.strip(), []).append(value.strip())
    return out


SERVICE = section(UNIT, "Service")
ONE = lambda key: SERVICE.get(key, [None])[-1]  # noqa: E731


def denied() -> list[ipaddress._BaseNetwork]:
    return [ipaddress.ip_network(value) for value in SERVICE["IPAddressDeny"]]


def test_it_has_its_own_user_which_is_not_root_and_not_the_back_ends():
    backend_user = re.search(r"^User=(\S+)", BOOTSTRAP.read_text(encoding="utf-8"), re.M).group(1)
    assert ONE("User") == ONE("Group") == "launchpad-feishu"
    assert ONE("User") not in ("root", backend_user, "")
    # the installer makes that user without a login, a home or another group
    install = INSTALL.read_text(encoding="utf-8")
    start = install.index("useradd")
    made = install[start:install.index('"$SERVICE_USER"', start)]
    for flag in ("--system", "--no-create-home", "--shell /usr/sbin/nologin", "--user-group"):
        assert flag in made, flag
    assert "sudo" not in made and "--groups" not in made


def test_its_two_secrets_are_handed_over_by_systemd_and_nothing_else_carries_one():
    assert sorted(SERVICE["LoadCredential"]) == [
        "app-secret:/run/launchpad-feishu-secret/app-secret",
        "channel-key:/etc/launchpad-feishu/channel-key"]
    # no secret in the environment: one file of settings, and it names none
    assert SERVICE["EnvironmentFile"] == ["/etc/launchpad-feishu/channel.env"]
    assert "Environment" not in SERVICE and "SetCredential" not in SERVICE
    written = COMMAND.read_text(encoding="utf-8")
    env_file = written[written.index("ENVFILE\n") + 8:written.index("\nENVFILE\n")]
    names = re.findall(r"^([A-Z_]+)=", env_file, re.M)
    assert names == ["LAUNCHPAD_CHANNEL_ID", "LAUNCHPAD_AGENT_ID", "FEISHU_APP_ID",
                     "FEISHU_TENANT_KEY", "LAUNCHPAD_URL", "FEISHU_SECRET_PARAMETER", "AWS_REGION"]
    assert not any(re.search(r"SECRET$|KEY$|TOKEN|PASSWORD", name) and name != "FEISHU_TENANT_KEY"
                   for name in names)
    # the key file is root's alone; root's copy of the application secret is out of reach
    assert 'chmod 0600 "$ETC/channel-key.new"' in written
    assert "-/run/launchpad-feishu-secret" in SERVICE["InaccessiblePaths"]


@pytest.mark.parametrize("address", [
    "169.254.169.254",          # the instance metadata service: the host's role
    "fd00:ec2::254",            # … over IPv6
    "169.254.170.2",            # the container credentials address
    "169.254.169.253", "fd00:ec2::253",   # link-local resolver addresses
    "10.0.0.1", "172.16.5.4", "172.31.255.254", "192.168.1.1", "100.64.0.1",   # the VPC
    "fe80::1", "fd12:3456::1",
])
def test_it_cannot_reach_the_hosts_role_or_any_private_address(address):
    target = ipaddress.ip_address(address)
    assert any(target in network for network in denied() if network.version == target.version)


def test_the_metadata_service_is_denied_by_name_on_both_address_families():
    """`fc00::/7` covers the IPv6 metadata address too; the line that names it stays, so
    that narrowing the wide range one day does not open the host's role."""
    assert "169.254.0.0/16" in SERVICE["IPAddressDeny"]
    assert "fd00:ec2::/32" in SERVICE["IPAddressDeny"]


def test_it_reaches_loopback_and_public_addresses_only():
    # IPAddressAllow wins over IPAddressDeny: it must name loopback and nothing wider
    assert SERVICE["IPAddressAllow"] == ["localhost"]
    for public in ("203.0.113.9", "2001:db8::1"):
        target = ipaddress.ip_address(public)
        assert not any(target in n for n in denied() if n.version == target.version)
    assert ONE("RestrictAddressFamilies") == "AF_INET AF_INET6 AF_UNIX"
    assert ONE("SocketBindDeny") == "any"                    # enforced only by a systemd with BPF


def test_it_sees_nothing_of_the_console_on_disk():
    assert ONE("ProtectHome") == "yes" and ONE("ProtectSystem") == "strict"
    hidden = [value.lstrip("-") for value in SERVICE["InaccessiblePaths"]]
    # the back end's checkout, ledger and session secret are under /home …
    backend_dir = re.search(r"^WorkingDirectory=(\S+)", BOOTSTRAP.read_text(encoding="utf-8"),
                            re.M).group(1)
    assert backend_dir.startswith("/home/")
    # … the data volume is mounted where data-volume.sh says, the settings in /etc/launchpad
    mount = re.search(r'HOST_STATE_MOUNT="\$\{LAUNCHPAD_STATE_MOUNT:-([^}]+)\}"',
                      DATA_VOLUME.read_text(encoding="utf-8")).group(1)
    for path in ("/etc/launchpad", mount):
        assert path in hidden, path
    assert "/etc/launchpad" in SERVICE["InaccessiblePaths"]   # not optional: it is always there
    # the system bus and snapd's sockets are out of sight (AF_UNIX stays for the loop)
    for path in ("/run/dbus/system_bus_socket", "/run/snapd.socket", "/run/snapd-snap.socket"):
        assert f"-{path}" in SERVICE["InaccessiblePaths"], path
    assert ONE("PrivateTmp") == "yes" and ONE("UMask") == "0077"
    # its own state, and only that, is writable
    assert ONE("StateDirectory") == "launchpad-feishu" and ONE("StateDirectoryMode") == "0700"
    assert "ReadWritePaths" not in SERVICE and "BindPaths" not in SERVICE


def test_it_has_no_privilege_and_no_way_to_one():
    assert ONE("NoNewPrivileges") == "yes"
    assert SERVICE["CapabilityBoundingSet"] == [""] and SERVICE["AmbientCapabilities"] == [""]
    for key in ("RestrictSUIDSGID", "RestrictNamespaces", "ProtectKernelTunables",
                "ProtectKernelModules", "ProtectControlGroups", "LockPersonality",
                "PrivateDevices"):
        assert ONE(key) == "yes", key
    assert "@system-service" in SERVICE["SystemCallFilter"]
    assert any(value.startswith("~") and "@privileged" in value
               for value in SERVICE["SystemCallFilter"])


def test_it_runs_from_opt_on_the_system_python_and_calls_no_cloud_api():
    start = ONE("ExecStart")
    assert start == "/opt/launchpad-feishu/venv/bin/python -m feishu_channel"
    assert "/home" not in start and "uv run" not in start
    assert ONE("WorkingDirectory") == "/opt/launchpad-feishu/app"
    install = INSTALL.read_text(encoding="utf-8")
    # the interpreters uv manages live under /home, which the process cannot see
    assert 'SYSTEM_PYTHON="${LAUNCHPAD_FEISHU_PYTHON:-/usr/bin/python3}"' in install
    assert '"$UV" venv --python "$SYSTEM_PYTHON"' in install
    assert "--require-hashes" in install and "--frozen" in install
    # nothing in the unit gives it cloud settings; the region is the root step's
    assert not [key for key in SERVICE if key.startswith("AWS")]


def test_the_application_secret_is_fetched_by_root_in_its_own_unit():
    unit = section(UNIT, "Unit")
    assert unit["Requires"] == ["launchpad-feishu-secret.service"]
    assert unit["PartOf"] == ["launchpad-feishu-secret.service"]     # a new secret restarts it
    assert "launchpad-feishu-secret.service" in unit["After"][0]
    secret = section(SECRET_UNIT, "Service")
    assert "User" not in secret                      # root: the host's role is used HERE
    assert secret["Type"] == ["oneshot"] and secret["RemainAfterExit"] == ["yes"]
    assert secret["RuntimeDirectory"] == ["launchpad-feishu-secret"]
    assert secret["RuntimeDirectoryMode"] == ["0700"] and secret["UMask"] == ["0077"]
    assert secret["ExecStart"] == ["/opt/launchpad-feishu/bin/fetch-app-secret"]
    fetch = FETCH.read_text(encoding="utf-8")
    # this environment's Feishu parameter and no other; never traced, echoed or an argument
    assert "launchpad-feishu-*-app-secret) ;;" in fetch and "umask 077" in fetch
    assert "set -x" not in fetch and "xtrace" not in fetch
    assert re.search(r'>"\$TMP" 2>/dev/null', fetch) and 'mv -f "$TMP" "$OUT"' in fetch
    assert not re.search(r'echo[^\n]*\$\(cat|cat "\$(OUT|TMP)"', fetch)
    # the operator's command names the same parameter for the environment
    assert "FEISHU_SECRET_PARAMETER=launchpad-feishu-$LAUNCHPAD_ENV_NAME-app-secret" in \
        COMMAND.read_text(encoding="utf-8")


def test_the_host_role_reads_that_one_parameter_and_the_template_says_so():
    template = (LAUNCHPAD / "infra" / "ec2" / "launchpad-cn-ec2.yaml").read_text(encoding="utf-8")
    name = "parameter/launchpad-feishu-${EnvName}-app-secret"
    allowed = template[template.index("Sid: ReadLaunchpadSecretParameters"):
                       template.index("Sid: SsmWriteLaunchpadSecretParameters")]
    assert name in allowed
    kept = template[template.index("Sid: SsmReadsNoOtherParameter"):]
    kept = kept[:kept.index("- Sid:", 10)]
    assert name in kept                       # the denial of every other parameter leaves it out
    written = template[template.index("Sid: SsmWriteLaunchpadSecretParameters"):
                       template.index("Sid: SsmReadCdkBootstrapVersion")]
    assert "feishu" not in written            # read only: the host never writes or deletes it


def test_the_scripts_parse_and_are_shellcheck_clean():
    scripts = [INSTALL, COMMAND, FETCH, PACKAGING / "probe-isolation.sh"]
    for script in scripts:
        subprocess.run(["bash", "-n", str(script)], check=True)
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    subprocess.run(["shellcheck", "-S", "warning", *map(str, scripts)], check=True)


def test_the_units_are_accepted_by_systemd_when_one_is_at_hand(tmp_path):
    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze not installed")
    done = subprocess.run(["systemd-analyze", "verify", str(UNIT), str(SECRET_UNIT)],
                          capture_output=True, text=True, check=False)
    ours = [line for line in done.stderr.splitlines()
            if "launchpad-feishu" in line and "is not executable" not in line
            and "Failed to open" not in line]
    assert ours == [], ours


def test_the_isolation_probe_tries_the_units_own_restrictions():
    probe = (PACKAGING / "probe-isolation.sh").read_text(encoding="utf-8")
    for tried in ("169.254.169.254", "fd00:ec2::254", "/etc/launchpad/env", "/home",
                  "/var/lib/launchpad-state", "/run/launchpad-feishu-secret/app-secret",
                  "/api/health", "/run/dbus/system_bus_socket", "cannot listen on a port",
                  "can start an event loop"):
        assert tried in probe, tried
    assert "SocketBindDeny=*" in probe
    for key in ("User=*", "IPAddress*=*", "Protect*=*", "InaccessiblePaths=*"):
        assert key in probe, key
