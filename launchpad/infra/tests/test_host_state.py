"""What a Launchpad host must not lose: the host state stack, the host template's side of
it, and the first-boot script that mounts the data volume.

* infra/ec2/launchpad-host-state.yaml — static: an encrypted, retained data volume and
  nothing else (the ledger has no backup: no bucket, no key).
* infra/ec2/launchpad-cn-ec2.yaml — the host attaches that volume and creates none, its
  role holds no KMS permission, and the first boot mounts the volume before it writes.
* infra/ec2/data-volume.sh — run for real against image files with the REAL `blkid` and
  `mkfs.ext4` (the decision "format or not" is the one that can destroy a ledger); only
  `aws`, `lsblk`, the mount commands and `systemctl` are fakes.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_ec2_template import _load, _resources_of_type, _script_text, _user_data_text

EC2 = Path(__file__).resolve().parents[1] / "ec2"
STATE_TEMPLATE = EC2 / "launchpad-host-state.yaml"
VOLUME_LIB = EC2 / "data-volume.sh"
ENV = "t9"
REGION = "cn-northwest-1"
VOLUME = "vol-0123456789abcdef0"


def _state() -> dict:
    import yaml
    from test_ec2_template import _CfnLoader

    return yaml.load(STATE_TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)


# ─── the host state stack ──────────────────────────────────────────────────────


def test_the_state_stack_is_what_outlives_a_host_and_nothing_else():
    """The data volume — and the permissions boundary of the roles the host makes, which
    outlive a host as well (tests/test_host_role_escalation.py)."""
    state = _state()
    resources = state["Resources"]
    # the ledger has no backup: no bucket, no key, nothing a host could upload to
    assert {name: r["Type"] for name, r in resources.items()} == {
        "DataVolume": "AWS::EC2::Volume",
        "RoleBoundary": "AWS::IAM::ManagedPolicy",
    }
    assert not any("Condition" in r for r in resources.values())
    assert set(state["Parameters"]) == {"EnvName", "AvailabilityZone", "DataVolumeSize"}
    assert set(state["Outputs"]) == {"EnvName", "DataVolumeId", "DataVolumeAvailabilityZone",
                                     "RoleBoundaryArn"}


def test_what_the_state_stack_holds_outlives_it_but_not_a_failed_first_creation():
    resources = _state()["Resources"]
    for name in ("DataVolume", "RoleBoundary"):
        # kept when the stack is deleted or the resource replaced; a first creation that
        # rolls back removes what it made (nothing holds data yet)
        assert resources[name]["DeletionPolicy"] == "RetainExceptOnCreate", name
        assert resources[name]["UpdateReplacePolicy"] == "Retain", name


def test_the_data_volume_is_encrypted_tagged_and_in_the_hosts_zone():
    volume = _state()["Resources"]["DataVolume"]["Properties"]
    assert volume["Encrypted"] is True
    assert volume["VolumeType"] == "gp3"
    assert volume["Size"] == {"Ref": "DataVolumeSize"}
    tags = {t["Key"]: t["Value"] for t in volume["Tags"]}
    assert tags["launchpad:env"] == {"Ref": "EnvName"}
    assert tags["launchpad:state"] == "host-data"
    # a volume attaches only within its zone, and where the host is placed is decided
    # outside both stacks (the host template's PublicSubnetId): the zone is a parameter
    # without a default, never "the first zone of the region"
    zone = _state()["Parameters"]["AvailabilityZone"]
    assert zone["Type"] == "AWS::EC2::AvailabilityZone::Name" and "Default" not in zone
    assert volume["AvailabilityZone"] == {"Ref": "AvailabilityZone"}
    assert _state()["Outputs"]["DataVolumeAvailabilityZone"]["Value"] == {
        "Ref": "AvailabilityZone"}
    assert "GetAZs" not in STATE_TEMPLATE.read_text(encoding="utf-8")
    size = _state()["Parameters"]["DataVolumeSize"]
    assert size["MinValue"] >= 20 and size["Default"] >= size["MinValue"]


def test_the_state_stack_names_its_environment_the_way_the_host_template_does():
    state, host = _state(), _load()
    param = state["Parameters"]["EnvName"]
    assert "Default" not in param
    assert param["AllowedPattern"] == host["Parameters"]["EnvName"]["AllowedPattern"]
    refused = json.dumps(state["Rules"]["EnvNameIsNamedAndNotFrozen"])
    for word in ('""', '"kb"'):
        assert word in refused


def test_the_state_stacks_volume_is_the_host_templates_parameter():
    outputs, params = _state()["Outputs"], _load()["Parameters"]
    assert outputs["DataVolumeId"]["Value"] == {"Ref": "DataVolume"}
    # no default: a host is never created without its state
    assert "Default" not in params["DataVolumeId"]
    assert re.fullmatch(params["DataVolumeId"]["AllowedPattern"], VOLUME)
    for bad in ("", "vol-xyz", "/dev/sdf"):
        assert not re.fullmatch(params["DataVolumeId"]["AllowedPattern"], bad)
    # the host takes nothing else from the state stack: no bucket or key to back up to
    assert not [name for name in params if "Backup" in name]
    assert not [name for name in _load()["Outputs"] if "Backup" in name]


# ─── the host template's side ──────────────────────────────────────────────────


def test_the_host_attaches_the_data_volume_and_creates_none():
    template = _load()
    instance = template["Resources"]["Instance"]["Properties"]
    assert instance["Volumes"] == [{"Device": "/dev/sdf", "VolumeId": {"Ref": "DataVolumeId"}}]
    # the volume is the state stack's: nothing in the host stack creates, replaces or
    # deletes one, so deleting the host stack cannot take the ledger with it
    assert _resources_of_type(template, "AWS::EC2::Volume") == []
    assert _resources_of_type(template, "AWS::EC2::VolumeAttachment") == []
    # the root disk is the only block device mapping, and goes with the instance
    assert [m["DeviceName"] for m in instance["BlockDeviceMappings"]] == ["/dev/sda1"]
    assert template["Outputs"]["DataVolumeId"]["Value"] == {"Ref": "DataVolumeId"}


def test_termination_protection_is_not_in_the_template():
    # A protected instance cannot be removed even by the rollback of its own failed
    # creation. scripts/deploy_cn.py turns protection on once the stack is complete and
    # reads it back (backend/tests/test_distribution_host_state.py).
    instance = _load()["Resources"]["Instance"]["Properties"]
    assert "DisableApiTermination" not in instance


def test_the_ops_role_decrypts_nothing_with_kms():
    # the ledger has no backup and so no key of one: no statement of the role names a kms:
    # action — but the one that ENCRYPTS a person's COA token for the data service
    # (contract amendment 20; test_host_role_escalation.py says what it may not do)
    role = _load()["Resources"]["InstanceRole"]["Properties"]
    statements = {s["Sid"]: s for p in role["Policies"] for s in p["PolicyDocument"]["Statement"]}
    assert "HostBackupKey" not in statements
    assert statements["EncryptUserTokensForTheDataService"]["Action"] == "kms:Encrypt"
    del statements["EncryptUserTokensForTheDataService"]
    with_kms = [
        sid
        for sid, s in statements.items()
        if any(
            str(a).startswith("kms:")
            for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])
        )
    ]
    assert with_kms == []


def test_the_ops_role_may_read_volumes_and_tag_its_own_data_volume_with_one_key_only():
    role = _load()["Resources"]["InstanceRole"]["Properties"]
    statements = {s["Sid"]: s for p in role["Policies"] for s in p["PolicyDocument"]["Statement"]}
    # Describe calls take no resource-level permission
    assert statements["DataVolumeRead"] == {
        "Sid": "DataVolumeRead",
        "Effect": "Allow",
        "Action": "ec2:DescribeVolumes",
        "Resource": "*",
    }
    record = statements["DataVolumeFormattedRecord"]
    assert record["Effect"] == "Allow" and record["Action"] == "ec2:CreateTags"
    # this ONE volume — the state stack's, by id — and this ONE tag key
    assert record["Resource"] == [
        {
            "Fn::Sub": "arn:${AWS::Partition}:ec2:${AWS::Region}:${AWS::AccountId}:"
            "volume/${DataVolumeId}"
        }
    ]
    assert record["Condition"] == {
        "ForAllValues:StringEquals": {"aws:TagKeys": ["launchpad:formatted"]}
    }
    # the key the script writes is the key the role may write
    assert 'HOST_STATE_FORMATTED_TAG="launchpad:formatted"' in VOLUME_LIB.read_text()
    # nothing else on the role writes or removes an EC2 tag, or touches a volume
    for sid, statement in statements.items():
        actions = statement["Action"]
        for action in actions if isinstance(actions, list) else [actions]:
            if action in ("ec2:CreateTags", "ec2:DeleteTags", "ec2:*") or "Volume" in action:
                assert sid in ("DataVolumeRead", "DataVolumeFormattedRecord"), (sid, action)


def test_the_data_volume_costs_the_user_data_stub_nothing():
    # the stub has no room (test_user_data_fits_the_ec2_limit…): the volume's id is read
    # from the stack's parameters by the body, not passed through bootstrap.env
    stub = _user_data_text()
    assert "DataVolumeId" not in stub
    lib = VOLUME_LIB.read_text(encoding="utf-8")
    assert 'aws cloudformation describe-stacks --stack-name "$stack"' in lib
    assert '"DataVolumeId"' in lib


def test_the_first_boot_mounts_the_data_volume_before_it_writes_anything():
    body = _script_text()
    mount = body.index('mount_host_state "$LAUNCHPAD_BOOT_STACK_NAME"')
    assert body.index("# <<< environment guard") < mount
    # before the toolchain, the secrets file and everything that runs in the checkout
    for later in (
        'require_cdk_toolkit "$LAUNCHPAD_BOOT_REGION"',
        "bash /tmp/nodesource-setup.sh",
        "} > /etc/launchpad/env",
        "(cd backend && uv sync)",
        "      make bootstrap\n",
        "install -d -m 0755 -o ubuntu -g ubuntu /home/ubuntu/launchpad-media",
    ):
        assert mount < body.index(later), later
    assert '. "$(dirname "${BASH_SOURCE[0]}")/data-volume.sh"' in body
    # the failure signal is armed by then: a host without its volume fails the stack
    assert body.index("trap 'signal_stack FAILURE || true' ERR") < mount


def test_the_backend_unit_refuses_to_start_without_the_data_volume():
    body = _script_text()
    unit = body[body.index("cat >/etc/systemd/system/launchpad-backend.service") :]
    unit = unit[: unit.index("\nUNIT\n")]
    assert 'LEDGER_DIR="$(readlink -f /home/ubuntu/launchpad)/data"' in body
    assert "RequiresMountsFor=$LEDGER_DIR" in unit
    assert "AssertPathIsMountPoint=$LEDGER_DIR" in unit


def test_the_first_boot_sets_no_backup_up():
    # no bucket or key in the env file, no timer installed: the ledger is not backed up
    body = _script_text()
    for word in ("HOST_BACKUP", "host-backup", "host_backup"):
        assert word not in body, word


def test_host_state_scripts_parse_and_are_shellcheck_clean():
    subprocess.run(["bash", "-n", str(VOLUME_LIB)], check=True)
    if shutil.which("shellcheck"):
        subprocess.run(["shellcheck", "-S", "warning", "-s", "bash", str(VOLUME_LIB)], check=True)


# ─── data-volume.sh, for real ──────────────────────────────────────────────────

REAL_TOOLS = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("blkid", "mkfs.ext4", "cmp")),
    reason="needs blkid and mkfs.ext4 (util-linux, e2fsprogs)",
)

FAKES = {
    # the stack's parameters, as `describe-stacks --query Stacks[0].Parameters` prints them;
    # and the volume's tags: `describe-volumes --query Volumes[0].Tags[].Key --output text`
    # prints the KEYS on one tab-separated line (checked against the real CLI and a real
    # volume). The launchpad:formatted
    # tag is the file $FAKE_RECORD: it exists = the key is on the volume, whatever its value.
    # FAKE_TAG_READ_FAILURES / FAKE_TAG_WRITE_FAILURES: that many first calls are refused.
    "aws": """#!/usr/bin/env bash
printf 'aws %s\\n' "$*" >> "$CALL_LOG"
denied() { echo "An error occurred ($1)" >&2; exit 254; }
first_calls_fail() {  # <counter-file> <how-many>
  local n; n=$(( $(cat "$1" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$1"
  [ "$n" -gt "${2:-0}" ] || denied UnauthorizedOperation
}
case "$1 $2" in
  "cloudformation describe-stacks")
    [ -z "${FAKE_AWS_FAIL:-}" ] || denied AccessDenied
    cat "$FAKE_PARAMETERS" ;;
  "ec2 describe-volumes")
    [ -z "${FAKE_TAGS_UNREADABLE:-}" ] || denied UnauthorizedOperation
    first_calls_fail "$FAKE_RECORD.reads" "${FAKE_TAG_READ_FAILURES:-0}"
    if [ -n "${FAKE_NO_TAGS_AT_ALL:-}" ]; then echo None; exit 0; fi
    printf 'Name\\tlaunchpad:env\\tlaunchpad:state'
    [ ! -e "$FAKE_RECORD" ] || printf '\\tlaunchpad:formatted'
    printf '\\n' ;;
  "ec2 create-tags")
    [ -z "${FAKE_TAG_WRITE_FAILS:-}" ] || denied UnauthorizedOperation
    first_calls_fail "$FAKE_RECORD.writes" "${FAKE_TAG_WRITE_FAILURES:-0}"
    printf '%s\\n' "$*" | sed -n 's/.*Value=\\([^ ]*\\).*/\\1/p' > "$FAKE_RECORD" ;;
  *) echo "unexpected aws call: $*" >&2; exit 2 ;;
esac
""",
    # the real blkid; FAKE_BLKID_RC_ON_PROBE="<n>:<rc>" makes the n-th `-o export` probe
    # exit <rc> instead (a probe that changes its mind)
    "blkid": """#!/usr/bin/env bash
case "$*" in
  *"-o export"*)
    n=$(( $(cat "$FAKE_RECORD.probes" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$FAKE_RECORD.probes"
    printf 'blkid probe %s\\n' "$n" >> "$CALL_LOG"
    [ "${FAKE_BLKID_RC_ON_PROBE%%:*}" != "$n" ] || exit "${FAKE_BLKID_RC_ON_PROBE##*:}" ;;
esac
exec "$REAL_BLKID" "$@"
""",
    # the real dd, or a device every read of which fails
    "dd": """#!/usr/bin/env bash
[ -z "${FAKE_DEVICE_UNREADABLE:-}" ] || { echo "dd: Input/output error" >&2; exit 1; }
exec "$REAL_DD" "$@"
""",
    # a retry's wait is recorded, not waited
    "sleep": """#!/usr/bin/env bash
printf 'sleep %s\\n' "$*" >> "$CALL_LOG"
""",
    # one line per attached disk: <path> <serial>
    "lsblk": """#!/usr/bin/env bash
[ -f "$FAKE_DISKS" ] && cat "$FAKE_DISKS"
exit 0
""",
    # the real mkfs.ext4, recorded (-F: an image file is not a block device)
    "mkfs.ext4": """#!/usr/bin/env bash
printf 'mkfs.ext4 %s\\n' "$*" >> "$CALL_LOG"
exec "$REAL_MKFS" -F "$@"
""",
    # a mount is remembered, not made: what is under the mount point IS the volume
    "mount": """#!/usr/bin/env bash
printf 'mount %s\\n' "$*" >> "$CALL_LOG"
grep -q " $1 " "$LAUNCHPAD_FSTAB" || { echo "mount: $1: not in fstab" >&2; exit 32; }
printf '%s\\n' "$1" >> "$FAKE_MOUNTS"
""",
    "umount": """#!/usr/bin/env bash
printf 'umount %s\\n' "$*" >> "$CALL_LOG"
grep -vxF "$1" "$FAKE_MOUNTS" > "$FAKE_MOUNTS.new"; mv "$FAKE_MOUNTS.new" "$FAKE_MOUNTS"
""",
    "mountpoint": """#!/usr/bin/env bash
[ "$1" = -q ] && shift
grep -qxF "$1" "$FAKE_MOUNTS"
""",
    "systemctl": """#!/usr/bin/env bash
printf 'systemctl %s\\n' "$*" >> "$CALL_LOG"
""",
}


class Host:
    """A scratch host: an image file for the volume, fakes on PATH, the library sourced."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, body in FAKES.items():
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.image = tmp / "volume.img"
        self.mount = tmp / "state"
        self.root = tmp / "checkout" / "launchpad"
        self.root.mkdir(parents=True)
        self.media = tmp / "media"
        self.fstab = tmp / "fstab"
        self.fstab.write_text("LABEL=cloudimg-rootfs / ext4 discard,commit=30 0 1\n")
        self.log = tmp / "calls.log"
        self.log.write_text("")
        self.mounts = tmp / "mounts"
        self.mounts.write_text("")
        self.disks = tmp / "disks"
        self.parameters = tmp / "parameters.json"
        # the volume's launchpad:formatted tag (no file / empty: the volume has no such tag)
        self.record = tmp / "formatted-record"
        self.set_parameters()
        self.attach()

    def set_parameters(self, **changed: str) -> None:
        values = {
            "EnvName": ENV,
            "DataVolumeId": VOLUME,
            **changed,
        }
        self.parameters.write_text(
            json.dumps(
                [
                    {"ParameterKey": k, "ParameterValue": v}
                    for k, v in values.items()
                    if v is not None
                ]
            )
        )

    def attach(self, volume: str = VOLUME) -> None:
        self.disks.write_text(
            f"/dev/nvme0n1 vol0aaaaaaaaaaaaaaaa\n{self.image} {volume.replace('-', '')}\n"
        )

    def blank_volume(self, megabytes: int = 64) -> None:
        with self.image.open("wb") as handle:
            handle.truncate(megabytes << 20)

    def new_encrypted_volume(self, megabytes: int = 64) -> None:
        """A new encrypted EBS volume as cn-northwest-1 hands one out:
        4096 zero bytes, then random-looking data. `blkid`
        recognises nothing on it — and it is not zeros."""
        self.blank_volume(megabytes)
        with self.image.open("r+b") as handle:
            handle.seek(4096)
            handle.write(os.urandom((2 << 20) - 4096))

    def run(self, env_name: str = ENV, **env: str) -> subprocess.CompletedProcess:
        owner = subprocess.run(
            ["id", "-un"], capture_output=True, text=True, check=True
        ).stdout.strip()
        script = (
            'set -Eeuo pipefail; . "$1"; '
            'mount_host_state the-stack "$2" "$3" "$4" "$5" "$6"; '
            'printf "VOLUME=%s\\n" "$HOST_STATE_DATA_VOLUME_ID"'
        )
        return subprocess.run(
            [
                "bash",
                "-c",
                script,
                "_",
                str(VOLUME_LIB),
                REGION,
                env_name,
                str(self.root),
                owner,
                str(self.media),
            ],
            capture_output=True,
            text=True,
            env={
                "PATH": f"{self.bin}:{os.environ['PATH']}:/usr/sbin:/sbin",
                "CALL_LOG": str(self.log),
                "FAKE_PARAMETERS": str(self.parameters),
                "FAKE_DISKS": str(self.disks),
                "FAKE_MOUNTS": str(self.mounts),
                "FAKE_RECORD": str(self.record),
                "LAUNCHPAD_STATE_PROBE_PAUSE": "0",
                "REAL_MKFS": shutil.which("mkfs.ext4") or "/sbin/mkfs.ext4",
                "REAL_BLKID": shutil.which("blkid") or "/usr/sbin/blkid",
                "REAL_DD": shutil.which("dd") or "/usr/bin/dd",
                "LAUNCHPAD_STATE_MOUNT": str(self.mount),
                "LAUNCHPAD_FSTAB": str(self.fstab),
                "LAUNCHPAD_STATE_WAIT": "0",
                "LAUNCHPAD_STATE_PARAMETER_ATTEMPTS": "1",
                **env,
            },
        )

    def calls(self, prefix: str) -> list[str]:
        return [line for line in self.log.read_text().splitlines() if line.startswith(prefix)]

    def filesystem(self) -> dict[str, str]:
        done = subprocess.run(
            ["blkid", "-p", "-o", "export", str(self.image)],
            capture_output=True,
            text=True,
            env={"PATH": f"{os.environ['PATH']}:/usr/sbin:/sbin"},
        )
        return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


@REAL_TOOLS
def test_a_new_volume_is_formatted_once_mounted_and_given_to_the_ledger(host):
    # what a new encrypted volume really looks like: not zeros (a script that demands
    # zeros stops here)
    host.new_encrypted_volume()
    assert host.filesystem() == {}
    done = host.run()
    assert done.returncode == 0, done.stderr
    assert f"VOLUME={VOLUME}\n" in done.stdout
    # formatted: a real ext4 filesystem with the label the next boot recognises
    assert len(host.calls("mkfs.ext4")) == 1
    # ...and the fact is recorded OFF the disk, on this volume, right after the mkfs and
    # before anything is mounted or written
    log = host.log.read_text().splitlines()
    [tagged] = host.calls("aws ec2 create-tags")
    assert tagged.startswith(
        f"aws ec2 create-tags --resources {VOLUME} --region {REGION} "
        "--tags Key=launchpad:formatted,Value=20"
    )
    assert (
        log.index(host.calls("mkfs.ext4")[0])
        < log.index(tagged)
        < log.index(host.calls("mount ")[0])
    )
    assert host.record.read_text().startswith("20")
    assert host.calls("aws ec2 describe-volumes") == [
        f"aws ec2 describe-volumes --volume-ids {VOLUME} --region {REGION} "
        "--query Volumes[0].Tags[].Key --output text"
    ]
    # nothing was on it: asked twice before the mkfs
    assert host.calls("blkid probe") == ["blkid probe 1", "blkid probe 2"]
    filesystem = host.filesystem()
    assert filesystem["TYPE"] == "ext4" and filesystem["LABEL"] == "lp-state"
    # fstab: by UUID, never fatal to the boot, and the two directories bound onto it
    data_dir = host.root / "data"
    block = host.fstab.read_text()
    assert block.startswith("LABEL=cloudimg-rootfs / ext4")  # what was there stays
    assert (
        f"UUID={filesystem['UUID']} {host.mount} ext4 "
        "defaults,nofail,x-systemd.device-timeout=60s 0 2"
    ) in block
    for source, target in ((host.mount / "data", data_dir), (host.mount / "media", host.media)):
        assert (
            f"{source} {target} none bind,nofail,x-systemd.requires-mounts-for={host.mount} 0 0"
        ) in block
    assert host.mounts.read_text().split() == [str(host.mount), str(data_dir), str(host.media)]
    # the marker names the environment; the directories exist for the owner
    assert (host.mount / ".launchpad-host-state").read_text() == f"env={ENV}\nvolume={VOLUME}\n"
    assert (host.mount / "data").is_dir() and (host.mount / "media").is_dir()
    # ...and no directory for staging backups beside them
    made = sorted(p.name for p in host.mount.iterdir() if p.is_dir() and p.name != "lost+found")
    assert made == ["data", "media"]
    assert host.calls("systemctl") == ["systemctl daemon-reload"]
    assert "with a new filesystem" in done.stdout


@REAL_TOOLS
def test_a_volume_that_carries_a_ledger_is_mounted_as_it_is_never_formatted(host):
    """The host is created again on the same volume: same data, no mkfs, one fstab block."""
    host.blank_volume()
    assert host.run().returncode == 0
    uuid = host.filesystem()["UUID"]
    (host.mount / "data" / "launchpad.db").write_text("the ledger")
    # a new instance: nothing mounted, a fresh root disk (fstab, checkout), the same volume
    host.mounts.write_text("")
    host.fstab.write_text("LABEL=cloudimg-rootfs / ext4 discard,commit=30 0 1\n")
    host.log.write_text("")
    done = host.run()
    assert done.returncode == 0, done.stderr
    assert host.calls("mkfs.ext4") == []
    assert host.calls("aws ec2 create-tags") == []  # the record is already there
    assert host.filesystem()["UUID"] == uuid
    assert (host.mount / "data" / "launchpad.db").read_text() == "the ledger"
    assert "with the filesystem it already carried" in done.stdout
    # and a second run on the same instance changes nothing
    before = host.fstab.read_text()
    host.log.write_text("")
    assert host.run().returncode == 0
    assert host.fstab.read_text() == before
    assert before.count("# >>> launchpad host state") == 1
    assert host.calls("mount ") == [] and host.calls("mkfs.ext4") == []


@REAL_TOOLS
@pytest.mark.parametrize("label", ["other-data", ""])
def test_a_volume_with_someone_elses_filesystem_is_refused_not_formatted(host, label):
    host.blank_volume()
    args = ["mkfs.ext4", "-q", "-F", *(["-L", label] if label else []), str(host.image)]
    subprocess.run(args, check=True, env={"PATH": f"{os.environ['PATH']}:/usr/sbin:/sbin"})
    before = host.image.read_bytes()
    done = host.run()
    assert done.returncode != 0
    assert "is NOT formatted" in done.stderr and "not a Launchpad data filesystem" in done.stderr
    assert host.calls("mkfs.ext4") == [] and host.calls("mount") == []
    assert host.image.read_bytes() == before
    assert "launchpad host state" not in host.fstab.read_text()


@REAL_TOOLS
@pytest.mark.parametrize("damage", ["wiped", "overwritten"])
def test_a_volume_that_was_formatted_before_is_never_formatted_again(host, damage):
    """The case the record exists for: the ledger's filesystem is no longer recognisable.
    On the disk that looks exactly like a new volume; the tag says it is not."""
    host.new_encrypted_volume()
    assert host.run().returncode == 0
    (host.mount / "data" / "launchpad.db").write_text("the ledger")
    with host.image.open("r+b") as handle:  # the superblock is gone
        handle.write(b"\0" * 8192 if damage == "wiped" else os.urandom(8192))
    assert host.filesystem() == {}
    before = host.image.read_bytes()
    host.mounts.write_text("")
    host.log.write_text("")
    done = host.run()
    assert done.returncode != 0
    assert "carries the launchpad:formatted record" in done.stderr
    assert "it is NOT formatted again" in done.stderr
    assert "There is no backup of the ledger" in done.stderr
    assert host.calls("mkfs.ext4") == [] and host.calls("mount") == []
    assert host.calls("aws ec2 create-tags") == []
    assert host.image.read_bytes() == before


@REAL_TOOLS
def test_a_boot_that_formatted_but_could_not_record_it_heals_on_the_next_boot(host):
    host.new_encrypted_volume()
    done = host.run(FAKE_TAG_WRITE_FAILS="1")
    # the boot stops (nothing mounted, nothing written), the filesystem stays
    assert done.returncode != 0
    assert "was formatted but the launchpad:formatted tag could not be written" in done.stderr
    assert len(host.calls("mkfs.ext4")) == 1 and host.calls("mount") == []
    assert not host.record.exists()
    uuid = host.filesystem()["UUID"]
    # next boot: a Launchpad filesystem without a record is used as it is, and recorded
    host.log.write_text("")
    done = host.run()
    assert done.returncode == 0, done.stderr
    assert host.calls("mkfs.ext4") == []
    assert len(host.calls("aws ec2 create-tags")) == 1
    assert host.record.read_text().startswith("20")
    assert host.filesystem()["UUID"] == uuid
    assert "with the filesystem it already carried" in done.stdout
    # and if that record cannot be written either, the boot stops again rather than run
    # on a volume that a later probe could mistake for new
    host.record.unlink()
    host.mounts.write_text("")
    done = host.run(FAKE_TAG_WRITE_FAILS="1")
    assert done.returncode != 0 and "tag could not be written" in done.stderr
    assert str(host.root / "data") not in host.mounts.read_text()


@REAL_TOOLS
def test_a_record_that_cannot_be_read_is_not_no_record(host):
    host.new_encrypted_volume()
    before = host.image.read_bytes()
    done = host.run(FAKE_TAGS_UNREADABLE="1")
    assert done.returncode != 0
    assert "cannot be told whether this volume was ever formatted" in done.stderr
    assert host.calls("mkfs.ext4") == [] and host.calls("mount") == []
    assert host.image.read_bytes() == before


@REAL_TOOLS
@pytest.mark.parametrize("value", ["", "None", "false"])
def test_the_record_is_the_tags_key_whatever_its_value(host, value):
    """Someone emptied the tag's value (the host's role could): it is still a record, and
    a damaged filesystem under it is still never formatted."""
    host.new_encrypted_volume()
    assert host.run().returncode == 0
    (host.mount / "data" / "launchpad.db").write_text("the ledger")
    host.record.write_text(value)
    with host.image.open("r+b") as handle:
        handle.write(os.urandom(8192))
    before = host.image.read_bytes()
    host.mounts.write_text("")
    host.log.write_text("")
    done = host.run()
    assert done.returncode != 0 and "it is NOT formatted again" in done.stderr
    assert host.calls("mkfs.ext4") == [] and host.image.read_bytes() == before


@REAL_TOOLS
def test_a_volume_without_any_tag_is_simply_without_the_record(host):
    # the CLI prints "None" for a volume that has no tag at all: not a key called None
    host.new_encrypted_volume()
    done = host.run(FAKE_NO_TAGS_AT_ALL="1")
    assert done.returncode == 0, done.stderr
    assert len(host.calls("mkfs.ext4")) == 1


@REAL_TOOLS
def test_a_device_that_cannot_be_read_is_never_taken_for_a_new_volume(host):
    """blkid exits 2 both for "nothing recognised" and for a device it could not read. A
    volume that holds a ledger, has lost its record and cannot be read must not be
    formatted: the device has to read before anything is concluded."""
    host.new_encrypted_volume()
    assert host.run().returncode == 0
    (host.mount / "data" / "launchpad.db").write_text("the ledger")
    host.record.unlink()  # the tag was removed by hand
    before = host.image.read_bytes()
    host.mounts.write_text("")
    host.log.write_text("")
    done = host.run(FAKE_DEVICE_UNREADABLE="1", FAKE_BLKID_RC_ON_PROBE="1:2")
    assert done.returncode != 0 and "cannot be read; nothing was formatted" in done.stderr
    assert host.calls("mkfs.ext4") == [] and host.calls("blkid probe") == []
    assert host.image.read_bytes() == before


@REAL_TOOLS
@pytest.mark.parametrize("second", [0, 8])
def test_two_probes_that_disagree_format_nothing(host, second):
    host.new_encrypted_volume()
    before = host.image.read_bytes()
    done = host.run(FAKE_BLKID_RC_ON_PROBE=f"2:{second}")
    assert done.returncode != 0
    assert f"two probes of {host.image} disagree (the second exited {second})" in done.stderr
    assert host.calls("blkid probe") == ["blkid probe 1", "blkid probe 2"]
    assert host.calls("mkfs.ext4") == [] and host.image.read_bytes() == before
    assert not host.record.exists()


@REAL_TOOLS
def test_reading_and_writing_the_record_are_retried(host):
    """The role's policy can lag the instance by seconds: both calls try again."""
    host.new_encrypted_volume()
    done = host.run(
        FAKE_TAG_READ_FAILURES="2", FAKE_TAG_WRITE_FAILURES="2",
        LAUNCHPAD_STATE_PARAMETER_ATTEMPTS="3",
    )
    assert done.returncode == 0, done.stderr
    assert len(host.calls("aws ec2 describe-volumes")) == 3
    assert len(host.calls("aws ec2 create-tags")) == 3
    assert len(host.calls("mkfs.ext4")) == 1  # formatted once, however often the tag was tried
    assert host.calls("sleep 10") == ["sleep 10"] * 4
    assert host.record.read_text().startswith("20")


@REAL_TOOLS
def test_a_record_that_stays_unreadable_after_every_attempt_stops_the_boot(host):
    host.new_encrypted_volume()
    done = host.run(FAKE_TAG_READ_FAILURES="2", LAUNCHPAD_STATE_PARAMETER_ATTEMPTS="2")
    assert done.returncode != 0
    assert "cannot be told whether this volume was ever formatted" in done.stderr
    assert len(host.calls("aws ec2 describe-volumes")) == 2
    assert host.calls("mkfs.ext4") == []


@REAL_TOOLS
def test_a_zero_filled_volume_is_new_as_well(host):
    host.blank_volume()
    assert host.run().returncode == 0
    assert len(host.calls("mkfs.ext4")) == 1 and host.record.read_text().startswith("20")


@REAL_TOOLS
def test_another_environments_volume_is_refused_and_unmounted(host):
    host.blank_volume()
    assert host.run().returncode == 0
    (host.mount / "data" / "launchpad.db").write_text("their ledger")
    host.mounts.write_text("")
    host.log.write_text("")
    done = host.run(env_name="zz")
    assert done.returncode != 0
    assert f"was written by environment '{ENV}', this host is 'zz'" in done.stderr
    assert host.calls("umount") == [f"umount {host.mount}"]
    assert str(host.root / "data") not in host.mounts.read_text()
    assert (host.mount / "data" / "launchpad.db").read_text() == "their ledger"


@REAL_TOOLS
def test_a_volume_with_data_but_no_marker_is_refused(host):
    host.blank_volume()
    assert host.run().returncode == 0
    (host.mount / "data" / "launchpad.db").write_text("whose?")
    (host.mount / ".launchpad-host-state").unlink()
    host.mounts.write_text("")
    done = host.run()
    assert done.returncode != 0 and "cannot be told whose data this is" in done.stderr
    assert str(host.root / "data") not in host.mounts.read_text()


@REAL_TOOLS
def test_files_already_on_the_root_disk_are_not_hidden_under_the_mount(host):
    host.blank_volume()
    (host.root / "data").mkdir()
    (host.root / "data" / "launchpad.db").write_text("written before the mount")
    done = host.run()
    assert done.returncode != 0 and "would hide them" in done.stderr
    assert host.calls("mount") == [] and host.calls("mkfs.ext4") == [
        f"mkfs.ext4 -q -L lp-state -m 0 {host.image}"
    ]
    assert "launchpad host state" not in host.fstab.read_text()


def test_a_volume_that_never_appears_stops_the_boot(host):
    host.blank_volume()
    host.disks.write_text("/dev/nvme0n1 vol0aaaaaaaaaaaaaaaa\n")
    done = host.run()
    assert done.returncode != 0
    assert f"volume {VOLUME} did not appear as a block device within 0s" in done.stderr
    assert host.calls("mkfs.ext4") == [] and host.calls("mount") == []
    assert not host.mount.exists()


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"DataVolumeId": None}, "has no DataVolumeId parameter"),
        ({"DataVolumeId": "/dev/sdf"}, "has no DataVolumeId parameter"),
    ],
)
def test_a_stack_without_a_data_volume_parameter_stops_the_boot(host, changed, why):
    host.blank_volume()
    host.set_parameters(**changed)
    done = host.run()
    assert done.returncode != 0 and why in done.stderr
    assert host.calls("mkfs.ext4") == [] and host.calls("mount") == []


def test_parameters_that_cannot_be_read_stop_the_boot(host):
    host.blank_volume()
    done = host.run(FAKE_AWS_FAIL="1")
    assert done.returncode != 0 and "could not be read" in done.stderr
    assert host.calls("aws") == [
        "aws cloudformation describe-stacks --stack-name the-stack --region cn-northwest-1 "
        "--query Stacks[0].Parameters --output json"
    ]
    assert host.calls("mkfs.ext4") == []
