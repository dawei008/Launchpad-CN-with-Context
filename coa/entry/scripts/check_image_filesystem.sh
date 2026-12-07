#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# Container-level check of the entry image's writable paths, as the task runs it on Fargate:
# read-only root file system, the task's user, and a task volume at the mount path.
#
# What Fargate does with that volume cannot be had from Docker directly, so the rule is applied here as the
# ECS documentation states it ("Use bind mounts with Amazon ECS", considerations): the volume is owned by
# root with mode 0755, unless the image declares the mount path with VOLUME - then it gets the ownership and
# mode the path has in the image. (A Docker named volume would copy them whether or not VOLUME is declared,
# and a bind mount never would; neither is what Fargate does - hence the volume is prepared explicitly and
# mounted with "nocopy".)
# The rule as modelled here is "ownership AND mode are taken from the image's path". The AWS page states that
# the permissions can be customised in the Dockerfile and demonstrates ownership (chown) only; that the mode
# is carried over as well is this script's reading, not something the page shows. The image does not depend
# on it: with the owner right, either mode (0700 from the image, or the default 0755) lets the user write.
#
#   1. the image is built; the mount path and the user come from the arguments (defaults: /tmp, 10001);
#   2. the volume is prepared by that rule and entry/scripts/image_fs_probe.py runs inside the image
#      (the real site mirror and the TLS loader's temporary file): must succeed;
#   3. control: the same probe against a root-owned 0755 volume - what a path NOT declared with VOLUME gets -
#      must fail with PermissionError. This proves the probe can see an image that does not declare the path.
#
# Usage: entry/scripts/check_image_filesystem.sh [mount-path] [user]
#   Run under the shared lock:  flock /tmp/coa-cn-gate.lock entry/scripts/check_image_filesystem.sh
#   CDK_DOCKER (or DOCKER) names the docker binary; builds and runs use host networking.
# Removes what it created, by name: containers coa-entry-fscheck-*, volume coa-entry-fscheck-vol,
# image coa-entry-fscheck:local. No AWS access; network only for the image build.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DOCKER="${CDK_DOCKER:-${DOCKER:-docker}}"
MOUNT="${1:-/tmp}"
RUN_AS="${2:-10001}"
IMAGE="coa-entry-fscheck:local"
VOLUME="coa-entry-fscheck-vol"
PREPARE="coa-entry-fscheck-prepare"
PROBE="coa-entry-fscheck-probe"

cleanup() {
  "$DOCKER" rm -f "$PREPARE" "$PROBE" >/dev/null 2>&1 || true
  "$DOCKER" volume rm "$VOLUME" >/dev/null 2>&1 || true
}
trap 'cleanup; "$DOCKER" image rm "$IMAGE" >/dev/null 2>&1 || true' EXIT
cleanup

"$DOCKER" build --network host -q -t "$IMAGE" "$ROOT/entry" >/dev/null

declared="$("$DOCKER" image inspect --format '{{json .Config.Volumes}}' "$IMAGE")"
image_user="$("$DOCKER" image inspect --format '{{.Config.User}}' "$IMAGE")"
if [ "$image_user" != "$RUN_AS" ]; then
  echo "FAIL: the image's USER is '$image_user', the task runs as '$RUN_AS'" >&2
  exit 1
fi

# prepare_volume fargate|undeclared : a fresh volume with the ownership and mode the rule gives it.
prepare_volume() {
  "$DOCKER" volume rm "$VOLUME" >/dev/null 2>&1 || true
  "$DOCKER" volume create "$VOLUME" >/dev/null
  local how='chown 0:0 /volume && chmod 0755 /volume'
  if [ "$1" = fargate ] && printf '%s' "$declared" | grep -q "\"$MOUNT\":"; then
    how="chown --reference='$MOUNT' /volume && chmod --reference='$MOUNT' /volume"
  fi
  "$DOCKER" run --rm --name "$PREPARE" --network host --user 0 --entrypoint /bin/sh \
    -v "$VOLUME:/volume:nocopy" "$IMAGE" -c "$how && stat -c '%u:%g %a' /volume"
}

probe() {
  "$DOCKER" run --rm --name "$PROBE" --network host --read-only --user "$RUN_AS" \
    -v "$VOLUME:$MOUNT:nocopy" \
    -e ENTRY_PUBLIC_ORIGIN=https://203.0.113.10:8443 -e AWS_REGION=cn-northwest-1 \
    -e ENTRY_SITE_DIR="$MOUNT/coa-entry-site" -e ENTRY_ALLOW_PLAINTEXT=true \
    --entrypoint python "$IMAGE" -c "$(cat "$ROOT/entry/scripts/image_fs_probe.py")"
}

echo "image declares volumes: $declared; user $image_user; mount path $MOUNT"
echo "volume as Fargate creates it for this image: $(prepare_volume fargate)"
if ! out="$(probe 2>&1)"; then
  echo "$out"
  echo "FAIL: the entry cannot write what it needs on the task volume at $MOUNT" >&2
  exit 1
fi
echo "$out" | tail -1

echo "control - volume of a path the image does not declare: $(prepare_volume undeclared)"
if out="$(probe 2>&1)"; then
  echo "$out" | tail -1
  echo "FAIL: the probe passed on a root-owned 0755 volume; it would not catch an image that does not declare the mount path" >&2
  exit 1
fi
if ! printf '%s' "$out" | grep -q '"mirrored": false'; then
  echo "$out"
  echo "FAIL: the control failed, but not because the site could not be mirrored" >&2
  exit 1
fi
echo "$out" | tail -1
echo "OK: writable as on Fargate; on the root-owned 0755 control the site cannot be mirrored"
