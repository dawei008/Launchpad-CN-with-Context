#!/usr/bin/env bash
# The build inputs the image builds take from this host (build-inputs.sha256 lists
# them): the spaCy model wheel and the Ontop archive, which have no mirror inside
# the region, and the PyTorch CPU wheel, which pip gets from the in-region mirror
# at about 180 KiB/s (sixteen minutes a build; curl gets the same file at full
# speed). Copy them from the environment's own artifact bucket to the directory the
# file service serves, check them, and check that the service is enabled at boot,
# running, and answers for each. Run on the build host, as root.
#
#   fetch-build-inputs.sh            copy, verify the files, verify the service
#   fetch-build-inputs.sh --check    verify only (run it before every deploy)
#
# Why a file service: an image build cannot take these from S3. Without an ICP
# filing an anonymous or presigned S3 GET answers 401 in the China partition, so the
# host copies them with its role and serves them to the builds on 172.17.0.1, an
# address of the host's own that build containers reach and nothing outside the host
# does (the interface lpcoa0, or docker's bridge on a host that has no such
# interface). The address, port and paths are part of the images' asset
# hashes: they stay the same.
#
# Which bucket: /etc/lpcoa/buildhost.env, written when the host was created. There
# is no default and no other bucket is read.
#
# Exit status: 0 every file is the pinned one and the service serves them all;
# 1 otherwise (the message says what); 2 usage error.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST_ENV="${LPCOA_HOST_ENV:-/etc/lpcoa/buildhost.env}"
SERVED_DIR="${LPCOA_BUILD_INPUTS_DIR:-/opt/coa-build-inputs}"
SUMS="${HERE}/build-inputs.sha256"
SERVICE=lpcoa-build-inputs.service
SERVICE_URL=http://172.17.0.1:8765

MODE=fetch
case "${1:-}" in
  "") ;;
  --check) MODE=check ;;
  -h | --help)
    sed -n '2,23p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  *)
    echo "fetch-build-inputs: unknown argument '$1' (use --check or no argument)" >&2
    exit 2
    ;;
esac

say() { echo "fetch-build-inputs: $*"; }
fail() {
  echo "fetch-build-inputs: ERROR: $*" >&2
  exit 1
}

[ -r "$SUMS" ] || fail "cannot read ${SUMS}"
mapfile -t FILES < <(awk 'NF == 2 {print $2}' "$SUMS")
[ "${#FILES[@]}" -gt 0 ] || fail "${SUMS} names no file"

if [ "$MODE" = fetch ]; then
  [ -r "$HOST_ENV" ] || fail "cannot read ${HOST_ENV}: this is not a build host created from buildhost.yaml"
  # shellcheck disable=SC1090 # written by the stack's first-boot script
  . "$HOST_ENV"
  [ -n "${LPCOA_ARTIFACT_BUCKET:-}" ] || fail "${HOST_ENV} does not name the artifact bucket"
  [ -n "${LPCOA_REGION:-}" ] || fail "${HOST_ENV} does not name the region"
  for file in "${FILES[@]}"; do
    install -d -m 0755 "$(dirname "${SERVED_DIR}/${file}")"
    # One `cp` per file: it needs s3:GetObject only and fails loudly.
    say "copying s3://${LPCOA_ARTIFACT_BUCKET}/build-inputs/${file}"
    aws s3 cp --only-show-errors --region "$LPCOA_REGION" \
      "s3://${LPCOA_ARTIFACT_BUCKET}/build-inputs/${file}" "${SERVED_DIR}/${file}" \
      || fail "could not copy build-inputs/${file} from the artifact bucket (was it uploaded? README.md, 'build inputs')"
    chmod 0644 "${SERVED_DIR}/${file}"
  done
fi

# An empty or wrong directory serves 404s or the wrong file, and the build fails minutes later.
(cd "$SERVED_DIR" && sha256sum -c "$SUMS") || fail "the files under ${SERVED_DIR} are not the pinned ones (above)"

[ "$(systemctl is-enabled "$SERVICE" 2>/dev/null)" = enabled ] \
  || fail "${SERVICE} is not enabled: it would not start after a reboot (systemctl enable ${SERVICE})"
systemctl is-active --quiet "$SERVICE" \
  || fail "${SERVICE} is not running (systemctl status ${SERVICE}; it binds 172.17.0.1, which the host must have: ip -4 addr)"
for file in "${FILES[@]}"; do
  curl -fsSI --max-time 10 "${SERVICE_URL}/${file}" >/dev/null \
    || fail "${SERVICE_URL}/${file} does not answer 200"
  say "ok: ${SERVICE_URL}/${file}"
done
say "all ${#FILES[@]} build inputs are the pinned files; ${SERVICE} is enabled, running, and serves them"
