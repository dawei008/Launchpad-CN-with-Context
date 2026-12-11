#!/usr/bin/env bash
# The console with COA's data pages, end to end on one machine: a real Keycloak, the real
# Launchpad backend and frontend build, the console's site as its host renders it, and a
# stand-in for what answers behind COA's entry (fake_coa.py). It is where the browser-driven
# acceptance items are walked before a deployment exists.
#
# It is the console's own sign-in harness (launchpad/tests/e2e/oidc-local/env.sh, unmodified,
# on its own ports and state) with two things changed after it is up:
#
#   * behind the entry, fake_coa.py takes the place of the harness's own stand-in: it
#     remembers what the pages create, so the items' flows can be walked, where the harness's
#     answers three fixed reads;
#   * the entry also answers /runtime-config.json, as COA's entry does: the runner asks it
#     which deployment it is.
#   * the console's site answers /_e2e_uploads/, where the stand-in tells the pages to put
#     uploaded documents (in a deployment: presigned S3 addresses).
#
# What the console's host provides for the pages (/runtime-config.json at the console's
# address; /coa/api/, /coa/agentcore/... forwarded to the entry) is the harness's, rendered by
# the host's own scripts (launchpad/infra/ec2/data-pages.sh, nginx-site.sh).
#
#   env.sh up | down | vars | reset
#
# Needs launchpad/frontend/dist (npm ci && npx vite build) and launchpad/backend synced
# (uv sync --frozen), the Keycloak image coa-idp-local-keycloak:local, nginx. State lives under
# /dev/shm and `down` removes it together with the two containers. Nothing here reaches AWS.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
L1="$REPO/launchpad/tests/e2e/oidc-local/env.sh"
# Names and state are given from outside for a copy that runs beside another one (gate.sh gives
# each run its own); the defaults are the copy a person starts by hand.
export OIDC_E2E_STATE="${OIDC_E2E_STATE:-/dev/shm/lpcoa/coa-e2e-console-local}"
export OIDC_E2E_PG_NAME="${OIDC_E2E_PG_NAME:-coa-e2e-console-pg}" OIDC_E2E_KC_NAME="${OIDC_E2E_KC_NAME:-coa-e2e-console-kc}"
export OIDC_E2E_PORT_SHIFT="${OIDC_E2E_PORT_SHIFT:-80}"     # next to a copy another session started
FAKE_PORT=$((28801 + OIDC_E2E_PORT_SHIFT))                   # the harness's port for "behind the entry"
PREFIX="${COA_E2E_LOCAL_PREFIX:-coa9}" ENVNAME="${COA_E2E_LOCAL_ENV:-local}"

fake_stop() {
  for pid in "$OIDC_E2E_STATE/fake.pid" "$OIDC_E2E_STATE/coa-stub.pid"; do
    if [ -s "$pid" ]; then kill "$(cat "$pid")" 2>/dev/null || true; fi
    rm -f "$pid"
  done
}

fake_start() {
  fake_stop
  eval "$("$L1" vars | sed 's/^/export E2E_/')"
  for _ in $(seq 1 40); do   # the port is free once the harness's stand-in has gone
    curl -fsS --noproxy '*' "http://127.0.0.1:$FAKE_PORT/healthz" >/dev/null 2>&1 || break; sleep 0.25
  done
  PYTHONDONTWRITEBYTECODE=1 nohup python3 "$HERE/fake_coa.py" --port "$FAKE_PORT" --issuer "$E2E_ISSUER" \
      --prefix "$PREFIX" --env "$ENVNAME" --log "$OIDC_E2E_STATE/coa-requests.jsonl" \
      >"$OIDC_E2E_STATE/fake.log" 2>&1 &
  echo $! >"$OIDC_E2E_STATE/fake.pid"
  for _ in $(seq 1 60); do
    curl -fsS --noproxy '*' "http://127.0.0.1:$FAKE_PORT/runtime-config.json" >/dev/null 2>&1 && return 0; sleep 0.5
  done
  echo "the stand-in for COA's entry did not start; see $OIDC_E2E_STATE/fake.log" >&2; return 1
}

up() {
  "$L1" up
  fake_start
  python3 - "$OIDC_E2E_STATE" "$FAKE_PORT" <<'PY'
import pathlib
import sys

state, port = sys.argv[1], sys.argv[2]
conf = pathlib.Path(state, "nginx", "nginx.conf")
text = conf.read_text()
health = f"  location = /healthz {{ proxy_pass http://127.0.0.1:{port}; }}"
assert text.count(health) == 1, "the entry's /healthz location is the anchor"
config = f"  location = /runtime-config.json {{ proxy_pass http://127.0.0.1:{port}; }}"
text = text.replace(health, health + "\n" + config, 1)
# Uploads of documents go to presigned S3 addresses in a deployment. The stand-in hands out a
# path on the console's own address instead, and the console's site gets that one location.
assets = "  location /assets/ {"
assert text.count(assets) == 1, "the console site's /assets/ location is the anchor"
uploads = f"  location /_e2e_uploads/ {{ proxy_pass http://127.0.0.1:{port}; client_max_body_size 50m; }}\n"
conf.write_text(text.replace(assets, uploads + assets, 1))
PY
  nginx -s reload -p "$OIDC_E2E_STATE/nginx/" -c "$OIDC_E2E_STATE/nginx/nginx.conf" 2>/dev/null
  vars
}

vars() {  # what run.py is given (no secret values; the passwords are files under $STATE/secrets)
  "$L1" vars
  printf '%s\n' "PREFIX=$PREFIX" "ENVNAME=$ENVNAME" "FAKE=http://127.0.0.1:$FAKE_PORT" \
    "CA_FILE=$OIDC_E2E_STATE/certs/ca.pem" "SECRETS=$OIDC_E2E_STATE/secrets"
}

case "${1:-}" in
  up) up ;;
  down) fake_stop; "$L1" down ;;
  vars) vars ;;
  reset) fake_start ;;   # the stand-in forgets everything; the realm and the console keep their accounts
  *) echo "usage: $0 up|down|vars|reset" >&2; exit 2 ;;
esac
