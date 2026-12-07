#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
#
# The entry and the shared token verifier against an OpenID Connect provider that is NOT
# the one deployed with the product: Dex, in a container on a loopback port. Starts it,
# runs entry/tests/test_other_provider_live.py against it, removes it again.
#
#   idp/scripts/run_other_provider.sh
#
# Environment:
#   OTHER_IDP_NAME   container name (default coa-other-idp)
#   OTHER_IDP_PORT   loopback port (default 28556)
#   OTHER_IDP_IMAGE  image (default ghcr.io/dexidp/dex:v2.41.1)
#
# The test run goes through the queue script of a shared host when HEAVY_RUN names one
# (tools/check/via-heavy-run.sh --now: under its memory cap, without waiting for a slot).
#
# Nothing here reaches AWS or any network but the image registry (when the image is not
# present). The container is removed on exit; the image is left as it was found.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NAME="${OTHER_IDP_NAME:-coa-other-idp}"
PORT="${OTHER_IDP_PORT:-28556}"
IMAGE="${OTHER_IDP_IMAGE:-ghcr.io/dexidp/dex:v2.41.1}"
ISSUER="http://127.0.0.1:${PORT}/dex"
STATE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/${NAME}.XXXXXX")"

cleanup() {
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  rm -rf "$STATE_DIR"
}
trap cleanup EXIT

if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
  echo "run_other_provider: a container named $NAME exists; choose another OTHER_IDP_NAME" >&2
  trap - EXIT
  rm -rf "$STATE_DIR"
  exit 2
fi

console_secret="$(openssl rand -hex 24)"
audience_secret="$(openssl rand -hex 24)"
sed -e "s|__ISSUER__|$ISSUER|" -e "s|__CONSOLE_SECRET__|$console_secret|" -e "s|__AUDIENCE_SECRET__|$audience_secret|" \
  "$ROOT/idp/scripts/other_provider.yaml" >"$STATE_DIR/config.yaml"
chmod 644 "$STATE_DIR/config.yaml"
chmod 755 "$STATE_DIR"

echo "== $IMAGE on $ISSUER"
docker run -d --name "$NAME" -p "127.0.0.1:${PORT}:5556" \
  -v "$STATE_DIR/config.yaml:/etc/dex/config.yaml:ro" "$IMAGE" dex serve /etc/dex/config.yaml >/dev/null
for _ in $(seq 1 60); do
  if curl -fsS -o /dev/null "$ISSUER/.well-known/openid-configuration" 2>/dev/null; then
    break
  fi
  sleep 0.5
done
curl -fsS -o /dev/null "$ISSUER/.well-known/openid-configuration" || {
  echo "run_other_provider: the provider did not come up" >&2
  docker logs "$NAME" 2>&1 | tail -20 >&2
  exit 1
}

echo "== entry and shared verifier against it"
cd "$ROOT"
OTHER_IDP_ISSUER="$ISSUER" OTHER_IDP_CONSOLE_SECRET="$console_secret" PYTHONPATH="entry/src" \
  "$ROOT/../tools/check/via-heavy-run.sh" --now \
  uv run --frozen --no-sync pytest entry/tests/test_other_provider_live.py -p no:cacheprovider --no-cov -n 0 -rA -s "$@"
