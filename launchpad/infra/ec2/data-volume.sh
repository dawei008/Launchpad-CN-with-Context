#!/usr/bin/env bash
# The host's data volume — sourced (never executed) by infra/ec2/bootstrap-host.sh on the
# first boot, before anything is written under the checkout:
#
#   mount_host_state <stack-name> <region> <env-name> <launchpad-root> [owner] [media-dir]
#
# What a host must not lose lives on a volume of its own, not on the root disk that goes
# with the instance (docs/cn/interfaces/deploy.md §12):
#
#   <launchpad-root>/data          the SQLite ledger (data/launchpad.db), data/session_secret,
#                                  data/admin_session_generation, data/cdk-pending, the agent
#                                  build directories and the uv / npm caches
#   /home/<owner>/launchpad-media  the self-hosted media files, staged by hand
#
# The volume is a resource of the host state stack (infra/ec2/launchpad-host-state.yaml),
# attached by the host stack (Instance.Volumes, parameter DataVolumeId) and therefore not
# this instance's to delete: a new host created with the same DataVolumeId mounts the same
# data. Everything else on a host (/etc/launchpad, the certificates, the
# policy engine's key and store, config/launchpad.yaml) is written again from SSM, Secrets
# Manager, S3 and the stack's parameters by the first boot and `deploy_cn.py apply`, and
# stays on the root disk on purpose: a copy that outlived its instance would be stale.
#
# The volume's id comes from the host stack's own parameters, read here with the instance
# role (cloudformation:DescribeStacks) rather than passed through UserData, which has no
# room left (infra/tests/test_ec2_template.py keeps the stub under half the EC2 limit).
#
# What this does, in order — each step stops the boot (non-zero return, the caller's ERR
# trap signals FAILURE) rather than let the host come up on the root disk:
#   1. read DataVolumeId; refuse a stack that has none
#   2. wait for the volume to appear as a block device (EC2 attaches it while the instance
#      boots; found by its serial, which is the volume id, not by a device name)
#   3. the filesystem: a volume that already carries a Launchpad data filesystem is USED AS
#      IT IS; a volume is formatted only when blkid recognises nothing on it AND the volume
#      does not carry the launchpad:formatted tag this script writes after formatting (the
#      table at host_state_filesystem); anything else is refused, never formatted
#   4. mount it at /var/lib/launchpad-state (fstab, by UUID, `nofail`: a missing volume must
#      not drop the boot into emergency mode — the backend unit refuses to start without
#      the mount instead, see bootstrap-host.sh)
#   5. the marker <mount>/.launchpad-host-state names the environment: a volume written by
#      another environment is refused
#   6. bind <mount>/data and <mount>/media onto the two directories above (fstab too). A
#      bind mount, not a symlink: data/ stays a directory for git's ignore rule, for
#      scripts/host-update.sh's ownership scan and for every path the backend builds
#
# Sets HOST_STATE_DATA_VOLUME_ID.
#
# Test / ops knobs: LAUNCHPAD_STATE_MOUNT, LAUNCHPAD_FSTAB, LAUNCHPAD_STATE_WAIT (seconds
# to wait for the device, default 600), LAUNCHPAD_STATE_PARAMETER_ATTEMPTS (default 6; also
# the attempts to read the volume's tags), LAUNCHPAD_STATE_PROBE_PAUSE (seconds between the
# two probes of a volume that looks new, default 2).

HOST_STATE_MOUNT="${LAUNCHPAD_STATE_MOUNT:-/var/lib/launchpad-state}"
HOST_STATE_FSTAB="${LAUNCHPAD_FSTAB:-/etc/fstab}"
HOST_STATE_WAIT="${LAUNCHPAD_STATE_WAIT:-600}"
HOST_STATE_LABEL=lp-state
HOST_STATE_MARKER=.launchpad-host-state
HOST_STATE_FSTAB_BEGIN="# >>> launchpad host state (infra/ec2/data-volume.sh) — do not edit"
HOST_STATE_FSTAB_END="# <<< launchpad host state"
HOST_STATE_DATA_VOLUME_ID=""

_host_state_refuse() { echo "data volume: $*" >&2; return 1; }

# 1. The host stack's DataVolumeId parameter. Retried: the instance profile's credentials
#    can lag the instance by a few seconds.
host_state_parameters() {   # <stack-name> <region>
  local stack="$1" region="$2" raw="" attempt
  local attempts="${LAUNCHPAD_STATE_PARAMETER_ATTEMPTS:-6}"
  for attempt in $(seq 1 "$attempts"); do
    if raw="$(aws cloudformation describe-stacks --stack-name "$stack" --region "$region" \
        --query 'Stacks[0].Parameters' --output json)"; then
      break
    fi
    raw=""
    [ "$attempt" = "$attempts" ] || sleep 10
  done
  [ -n "$raw" ] || { _host_state_refuse "the parameters of stack $stack could not be read"; return 1; }
  HOST_STATE_DATA_VOLUME_ID="$(python3 -c '
import json, sys
rows = json.loads(sys.argv[1]) or []
found = {row.get("ParameterKey"): row.get("ParameterValue", "") for row in rows}
print(found.get("DataVolumeId", ""))
' "$raw")" || { _host_state_refuse "the parameters of stack $stack are not JSON"; return 1; }
  [[ "$HOST_STATE_DATA_VOLUME_ID" =~ ^vol-[0-9a-f]{8,17}$ ]] ||
    { _host_state_refuse "stack $stack has no DataVolumeId parameter (got '${HOST_STATE_DATA_VOLUME_ID}'): it is not from the current host template"; return 1; }
}

# 2. The block device of a volume id. On the instance types the template allows (Nitro)
#    an EBS volume is an NVMe device whose serial is the volume id without its dash; the
#    /dev/sdf of the attachment is not a name that exists on the host.
host_state_device() {   # <volume-id> → the device path; 1 when there is none (yet)
  local serial="${1//-/}" path found
  while read -r path found; do
    if [ "$found" = "$serial" ]; then printf '%s\n' "$path"; return 0; fi
  done < <(lsblk -dn -o PATH,SERIAL 2>/dev/null || true)
  return 1
}

host_state_wait_device() {   # <volume-id> [seconds] → the device path
  local volume="$1" wait="${2:-$HOST_STATE_WAIT}" deadline dev
  deadline=$((SECONDS + wait))
  while :; do
    if dev="$(host_state_device "$volume")" && [ -n "$dev" ]; then
      printf '%s\n' "$dev"; return 0
    fi
    [ "$SECONDS" -lt "$deadline" ] || break
    sleep 5
  done
  _host_state_refuse "volume $volume did not appear as a block device within ${wait}s — is it attached to this instance (Instance.Volumes), and free of any other instance?"
}

# 3. Use the filesystem that is there, or make one on a volume that was never formatted.
#
# What a volume's CONTENT can prove is limited: a new encrypted EBS volume does not read as
# zeros (measured in cn-northwest-1: the first 4096
# bytes are zero, the rest of the first MiB random-looking), so "nothing recognisable" looks the
# same on a new volume and on one whose filesystem was damaged. The proof is therefore kept
# OUTSIDE the disk: after formatting, the host writes the tag launchpad:formatted on the
# volume itself (the instance role may tag this one volume with this one key). From then on
#   the record exists, a Launchpad filesystem is there   → used as it is
#   the record exists, nothing recognisable is there     → REFUSED, never formatted (the
#                                                          ledger was here: restore, §12.3)
#   no record, nothing recognisable (probed twice)       → a new volume: formatted, recorded
#   no record, a Launchpad filesystem is there           → used as it is, and recorded now
#   anything else on it                                  → refused
# A record that cannot be read is not "no record": the boot stops. So does a device that
# cannot be read. The record is the tag's KEY; its value (a timestamp) is for people.
HOST_STATE_FORMATTED_TAG="launchpad:formatted"

# Does the volume carry the launchpad:formatted tag? Prints `yes` or `no`. The KEY decides,
# never the value: an empty value, or the text "None", is still a record. 1 when the
# volume's tags cannot be read (retried: the role's policy may still be settling).
host_state_formatted_record() {   # <volume-id> <region>
  local volume="$1" region="$2" keys key attempt
  local attempts="${LAUNCHPAD_STATE_PARAMETER_ATTEMPTS:-6}"
  local -a found=()
  for attempt in $(seq 1 "$attempts"); do
    # one line: the volume's tag keys, tab-separated ("None" when it has no tag at all)
    if keys="$(aws ec2 describe-volumes --volume-ids "$volume" --region "$region" \
        --query 'Volumes[0].Tags[].Key' --output text)"; then
      IFS=$'\t' read -ra found <<<"$keys" || true
      for key in "${found[@]}"; do
        if [ "$key" = "$HOST_STATE_FORMATTED_TAG" ]; then echo yes; return 0; fi
      done
      echo no; return 0
    fi
    [ "$attempt" = "$attempts" ] || sleep 10
  done
  return 1
}

# Write the record; retried like the read (the same policy may still be settling).
host_state_record_formatted() {   # <volume-id> <region>
  local attempt attempts="${LAUNCHPAD_STATE_PARAMETER_ATTEMPTS:-6}"
  for attempt in $(seq 1 "$attempts"); do
    if aws ec2 create-tags --resources "$1" --region "$2" \
        --tags "Key=$HOST_STATE_FORMATTED_TAG,Value=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >/dev/null; then
      return 0
    fi
    [ "$attempt" = "$attempts" ] || sleep 10
  done
  return 1
}

host_state_filesystem() {   # <device> <volume-id> <region> → prints `existing` or `new`; 1 = refused
  local dev="$1" volume="$2" region="$3" probe="" rc=0 fstype label record
  record="$(host_state_formatted_record "$volume" "$region")" || {
    _host_state_refuse "the tags of $volume cannot be read, so it cannot be told whether this volume was ever formatted; nothing was formatted"
    return 1
  }
  # The device must READ before anything is concluded from what is on it: blkid exits 2
  # both for "nothing recognised" and for a device it could not read (measured), and an
  # unreadable volume that holds a ledger must never look new.
  dd if="$dev" of=/dev/null bs=1M count=4 status=none 2>/dev/null || {
    _host_state_refuse "$dev cannot be read; nothing was formatted"
    return 1
  }
  probe="$(blkid -p -o export "$dev" 2>/dev/null)" || rc=$?
  case "$rc" in
    0)
      fstype="$(printf '%s\n' "$probe" | sed -n 's/^TYPE=//p' | head -1)"
      label="$(printf '%s\n' "$probe" | sed -n 's/^LABEL=//p' | head -1)"
      if [ "$fstype" = ext4 ] && [ "$label" = "$HOST_STATE_LABEL" ]; then
        if [ "$record" = no ]; then
          # formatted by a boot that stopped before it could say so
          host_state_record_formatted "$volume" "$region" ||
            { _host_state_refuse "the $HOST_STATE_FORMATTED_TAG tag could not be written on $volume"; return 1; }
        fi
        echo existing; return 0
      fi
      _host_state_refuse "$dev holds something that is not a Launchpad data filesystem (type '${fstype:-none}', label '${label:-none}'); it is NOT formatted. Attach the volume of the host state stack, or clear this one by hand if it really is disposable"
      ;;
    2)
      if [ "$record" = yes ]; then
        _host_state_refuse "$volume carries the $HOST_STATE_FORMATTED_TAG record (it was formatted for Launchpad before) but nothing recognisable is on $dev now; it is NOT formatted again. The ledger was on this volume: inspect it. There is no backup of the ledger; when it cannot be recovered the environment is deployed again from code (docs/cn/interfaces/deploy.md §12.3)"
        return 1
      fi
      # never formatted, and nothing on it — asked twice, a single probe must not decide
      sleep "${LAUNCHPAD_STATE_PROBE_PAUSE:-2}"
      rc=0
      blkid -p -o export "$dev" >/dev/null 2>&1 || rc=$?
      if [ "$rc" != 2 ]; then
        _host_state_refuse "two probes of $dev disagree (the second exited $rc); nothing was formatted"
        return 1
      fi
      mkfs.ext4 -q -L "$HOST_STATE_LABEL" -m 0 "$dev" >&2 ||
        { _host_state_refuse "mkfs.ext4 failed on $dev"; return 1; }
      # the record, before anything is written to the new filesystem
      host_state_record_formatted "$volume" "$region" ||
        { _host_state_refuse "$dev was formatted but the $HOST_STATE_FORMATTED_TAG tag could not be written on $volume; the next boot will use the filesystem and write it"; return 1; }
      echo new
      ;;
    *)
      _host_state_refuse "blkid could not probe $dev (exit $rc); nothing was formatted"
      ;;
  esac
}

# The managed block of fstab, replaced as a whole (idempotent).
_host_state_write_fstab() {   # <line>...
  local tmp line
  tmp="$(mktemp "${HOST_STATE_FSTAB}.XXXXXX")" || return 1
  if [ -f "$HOST_STATE_FSTAB" ]; then
    awk -v begin="$HOST_STATE_FSTAB_BEGIN" -v end="$HOST_STATE_FSTAB_END" '
      $0 == begin { skip = 1; next }
      $0 == end { skip = 0; next }
      !skip { print }
    ' "$HOST_STATE_FSTAB" >"$tmp"
  fi
  {
    printf '%s\n' "$HOST_STATE_FSTAB_BEGIN"
    for line in "$@"; do printf '%s\n' "$line"; done
    printf '%s\n' "$HOST_STATE_FSTAB_END"
  } >>"$tmp"
  chmod 0644 "$tmp" && mv -f "$tmp" "$HOST_STATE_FSTAB"
}

# Is anything in a directory (besides lost+found)?
_host_state_has_content() {   # <dir>
  [ -n "$(find "$1" -mindepth 1 -maxdepth 1 ! -name lost+found -print -quit 2>/dev/null)" ]
}

mount_host_state() {   # <stack-name> <region> <env-name> <launchpad-root> [owner] [media-dir]
  local stack="$1" region="$2" env_name="$3" root="$4" owner="${5:-ubuntu}"
  local media="${6:-/home/$owner/launchpad-media}"
  local dev kind uuid marker recorded data_dir group target source
  [ -d "$root" ] || { _host_state_refuse "$root is not a directory (the Launchpad checkout)"; return 1; }
  root="$(cd "$root" && pwd -P)"
  data_dir="$root/data"
  group="$(id -gn "$owner")" || { _host_state_refuse "no such user: $owner"; return 1; }

  host_state_parameters "$stack" "$region" || return 1
  echo "data volume: $HOST_STATE_DATA_VOLUME_ID (stack $stack)"
  dev="$(host_state_wait_device "$HOST_STATE_DATA_VOLUME_ID")" || return 1
  kind="$(host_state_filesystem "$dev" "$HOST_STATE_DATA_VOLUME_ID" "$region")" || return 1
  uuid="$(blkid -p -o value -s UUID "$dev")" && [ -n "$uuid" ] ||
    { _host_state_refuse "$dev has no filesystem UUID after preparation"; return 1; }

  # What would be hidden under a mount is refused, not shadowed: on a first boot neither
  # directory exists yet.
  for target in "$data_dir" "$media"; do
    if [ -d "$target" ] && ! mountpoint -q "$target" && _host_state_has_content "$target"; then
      _host_state_refuse "$target already holds files on the root disk; mounting the data volume over it would hide them. Move them onto the volume by hand first"
      return 1
    fi
  done

  install -d -m 0755 "$HOST_STATE_MOUNT" || return 1
  _host_state_write_fstab \
    "UUID=$uuid $HOST_STATE_MOUNT ext4 defaults,nofail,x-systemd.device-timeout=60s 0 2" \
    "$HOST_STATE_MOUNT/data $data_dir none bind,nofail,x-systemd.requires-mounts-for=$HOST_STATE_MOUNT 0 0" \
    "$HOST_STATE_MOUNT/media $media none bind,nofail,x-systemd.requires-mounts-for=$HOST_STATE_MOUNT 0 0" ||
    { _host_state_refuse "could not write $HOST_STATE_FSTAB"; return 1; }
  if ! mountpoint -q "$HOST_STATE_MOUNT"; then
    mount "$HOST_STATE_MOUNT" || { _host_state_refuse "mount $HOST_STATE_MOUNT failed"; return 1; }
  fi
  mountpoint -q "$HOST_STATE_MOUNT" ||
    { _host_state_refuse "$HOST_STATE_MOUNT is not a mount point after mount"; return 1; }

  marker="$HOST_STATE_MOUNT/$HOST_STATE_MARKER"
  if [ -f "$marker" ]; then
    recorded="$(sed -n 's/^env=//p' "$marker" | head -1)"
    if [ "$recorded" != "$env_name" ]; then
      umount "$HOST_STATE_MOUNT" || true
      _host_state_refuse "the volume was written by environment '${recorded}', this host is '$env_name'; it is not used"
      return 1
    fi
  elif [ "$kind" = existing ] && _host_state_has_content "$HOST_STATE_MOUNT"; then
    umount "$HOST_STATE_MOUNT" || true
    _host_state_refuse "the volume holds files but no $HOST_STATE_MARKER marker: it cannot be told whose data this is; it is not used"
    return 1
  else
    printf 'env=%s\nvolume=%s\n' "$env_name" "$HOST_STATE_DATA_VOLUME_ID" >"$marker" &&
      chmod 0644 "$marker" || { _host_state_refuse "could not write $marker"; return 1; }
  fi

  # only the top of each tree is given to the owner: what a reattached volume already
  # holds keeps its own ownership (the same uid on every host built from this template)
  install -d -m 0755 -o "$owner" -g "$group" "$HOST_STATE_MOUNT/data" "$HOST_STATE_MOUNT/media" || return 1
  for target in "$data_dir" "$media"; do
    [ -d "$target" ] || install -d -m 0755 -o "$owner" -g "$group" "$target" || return 1
    if ! mountpoint -q "$target"; then
      mount "$target" || { _host_state_refuse "mount $target failed"; return 1; }
    fi
    mountpoint -q "$target" || { _host_state_refuse "$target is not a mount point after mount"; return 1; }
  done
  # fstab changed: the generated mount units the backend unit waits for must exist
  systemctl daemon-reload || true
  source="a new filesystem"
  [ "$kind" = new ] || source="the filesystem it already carried"
  echo "data volume: $dev mounted at $HOST_STATE_MOUNT with $source; $data_dir and $media are on it"
}
