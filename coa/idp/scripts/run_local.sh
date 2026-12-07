#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# Local gate for the self-hosted identity provider (docs/cn/interfaces/idp.md).
#
# Starts PostgreSQL and the Keycloak image from idp/keycloak on host networking, puts a
# TLS reverse proxy with a throwaway self-signed CA in front of it on a non-standard port
# under /idp (standing in for the entry service), runs the initializer twice, and runs
# idp/scripts/verify_oidc.py before and after replacing the Keycloak container.
#
# Usage: idp/scripts/run_local.sh [--keep | --down]
#   --keep   leave everything running after the checks (stop it with --down).
#            Never start a kept instance under the shared gate lock
#            (flock /tmp/coa-cn-gate.lock ...): run --keep without the lock.
#   --down   only stop and remove what an earlier run left behind
# Ports (override by environment): IDP_GATE_PG_PORT 25432, IDP_GATE_KC_PORT 28080,
#   IDP_GATE_KC_MGMT_PORT 29000, IDP_GATE_ENTRY_PORT 28443, IDP_GATE_JWKS_PORT 28081,
#   IDP_GATE_LAUNCHPAD_PORT 28444 (the stand-in for the Launchpad console's back end, which
#   takes the logout notices: idp/scripts/logout_receiver.py).
# Names: IDP_GATE_NAME (default coa-idp-local) prefixes the containers, the volume, the
#   images and the state directory, so two checkouts can run the gate side by side when
#   each also has its own ports.
# Needs: docker, openssl, uv (run from the repo, after `make setup`).
# Removes only what it created, by name: containers <name>-pg, <name>-kc and
# <name>-jwks, volume <name>-pgdata, its proxy process and its state directory;
# then checks that none of them is left. No AWS access; network only for image pulls.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PG_PORT="${IDP_GATE_PG_PORT:-25432}"
KC_PORT="${IDP_GATE_KC_PORT:-28080}"
KC_MGMT_PORT="${IDP_GATE_KC_MGMT_PORT:-29000}"
ENTRY_PORT="${IDP_GATE_ENTRY_PORT:-28443}"
JWKS_PORT="${IDP_GATE_JWKS_PORT:-28081}"
LP_PORT="${IDP_GATE_LAUNCHPAD_PORT:-28444}"
ENTRY_IP="127.0.0.1"
GATE_NAME="${IDP_GATE_NAME:-coa-idp-local}"
PG_NAME="$GATE_NAME-pg"
KC_NAME="$GATE_NAME-kc"
JWKS_NAME="$GATE_NAME-jwks"
PG_VOLUME="$GATE_NAME-pgdata"
KC_IMAGE="$GATE_NAME-keycloak:local"
JWKS_IMAGE="$GATE_NAME-jwks:local"
PG_IMAGE="${IDP_GATE_PG_IMAGE:-postgres:17}"
STATE_DIR="${TMPDIR:-/tmp}/$GATE_NAME-gate"
# The one realm (fixed in the initializer); only the logout stand-in below needs its name here.
REALM="$(PYTHONPATH="$ROOT/idp/init" PYTHONDONTWRITEBYTECODE=1 python3 -c 'import idp_init; print(idp_init.REALM)')"

KEEP=false
DOWN_ONLY=false
for arg in "$@"; do
  case "$arg" in
    --keep) KEEP=true ;;
    --down) DOWN_ONLY=true ;;
    *)
      echo "unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

down() {
  local pid pid_file
  for pid_file in "$STATE_DIR/proxy.pid" "$STATE_DIR/receiver.pid"; do
    [ -f "$pid_file" ] || continue
    pid="$(cat "$pid_file")"
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 50); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
  done
  # -v: also remove the anonymous volumes the images declare.
  docker rm -f -v "$JWKS_NAME" "$KC_NAME" "$PG_NAME" >/dev/null 2>&1 || true
  docker volume rm "$PG_VOLUME" >/dev/null 2>&1 || true
  rm -rf "$STATE_DIR"
}

# Fails if anything this script creates still exists.
assert_clean() {
  local left=""
  for name in "$JWKS_NAME" "$KC_NAME" "$PG_NAME"; do
    if docker container inspect "$name" >/dev/null 2>&1; then left="$left container:$name"; fi
  done
  if docker volume inspect "$PG_VOLUME" >/dev/null 2>&1; then left="$left volume:$PG_VOLUME"; fi
  if [ -e "$STATE_DIR" ]; then left="$left dir:$STATE_DIR"; fi
  for port in "$PG_PORT" "$KC_PORT" "$KC_MGMT_PORT" "$ENTRY_PORT" "$JWKS_PORT" "$LP_PORT"; do
    if ss -ltn | grep -q ":$port "; then left="$left port:$port"; fi
  done
  if [ -n "$left" ]; then
    echo "cleanup incomplete:$left" >&2
    return 1
  fi
  echo "== cleanup verified: no container, volume, listener or state directory left"
}

finish() {
  local status=$?
  down
  assert_clean || status=1
  exit "$status"
}

if $DOWN_ONLY; then
  down
  assert_clean
  exit $?
fi

down
for port in "$PG_PORT" "$KC_PORT" "$KC_MGMT_PORT" "$ENTRY_PORT" "$JWKS_PORT" "$LP_PORT"; do
  if ss -ltn | grep -q ":$port "; then
    echo "port $port is in use; set IDP_GATE_*_PORT to a free one" >&2
    exit 2
  fi
done
mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
if ! $KEEP; then trap finish EXIT; fi

echo "== build the Keycloak image and the JWKS-only listener image"
docker build --network host -q -t "$KC_IMAGE" "$ROOT/idp/keycloak" >/dev/null
docker build --network host -q -t "$JWKS_IMAGE" "$ROOT/idp/jwks-proxy" >/dev/null

echo "== self-signed CA and entry certificate (SAN IP:$ENTRY_IP)"
(
  cd "$STATE_DIR"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=coa local gate CA" \
    -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout ca.key -out ca.pem 2>/dev/null
  openssl req -newkey rsa:2048 -nodes -subj "/CN=$ENTRY_IP" -keyout entry.key -out entry.csr 2>/dev/null
  printf 'subjectAltName=IP:%s\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' "$ENTRY_IP" >entry.ext
  openssl x509 -req -in entry.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 \
    -extfile entry.ext -out entry.pem 2>/dev/null
)

# Throwaway secrets for this run. They reach the containers and the scripts through the
# environment (docker -e NAME, without a value), never through a command line.
export POSTGRES_PASSWORD KC_DB_PASSWORD KC_BOOTSTRAP_ADMIN_CLIENT_SECRET IDP_ADMIN_PASSWORD
# The password the administrator chooses at the first sign-in, which the initial one forces.
export IDP_GATE_ADMIN_NEW_PASSWORD
IDP_GATE_ADMIN_NEW_PASSWORD="$(openssl rand -hex 12)Aa1"
POSTGRES_PASSWORD="$(openssl rand -hex 16)"
KC_DB_PASSWORD="$POSTGRES_PASSWORD"
KC_BOOTSTRAP_ADMIN_CLIENT_SECRET="$(openssl rand -hex 24)"
IDP_ADMIN_PASSWORD="$(openssl rand -hex 12)"

echo "== PostgreSQL on :$PG_PORT"
docker volume create "$PG_VOLUME" >/dev/null
docker run -d --name "$PG_NAME" --network host -v "$PG_VOLUME:/var/lib/postgresql/data" \
  -e POSTGRES_USER=keycloak -e POSTGRES_DB=keycloak -e POSTGRES_PASSWORD \
  "$PG_IMAGE" -p "$PG_PORT" -c listen_addresses=127.0.0.1 \
  -c ssl=on -c ssl_cert_file=/etc/ssl/certs/ssl-cert-snakeoil.pem \
  -c ssl_key_file=/etc/ssl/private/ssl-cert-snakeoil.key >/dev/null
for _ in $(seq 1 60); do
  docker exec "$PG_NAME" pg_isready -h 127.0.0.1 -p "$PG_PORT" -U keycloak >/dev/null 2>&1 && break
  sleep 1
done

# The gate's CA goes to Keycloak the way a deployment hands it in: as PEM text in
# KC_TRUSTED_CA_PEM, which the image's entry point writes into the truststore. Keycloak
# needs it for the one https call it makes itself, the logout notice to the console.
export KC_TRUSTED_CA_PEM
KC_TRUSTED_CA_PEM="$(cat "$STATE_DIR/ca.pem")"
start_keycloak() {
  docker run -d --name "$KC_NAME" --network host \
    -e KC_TRUSTED_CA_PEM \
    -e KC_HOSTNAME="https://$ENTRY_IP:$ENTRY_PORT/idp" \
    -e KC_HTTP_ENABLED=true -e KC_HTTP_HOST=127.0.0.1 -e KC_HTTP_PORT="$KC_PORT" \
    -e KC_HTTP_MANAGEMENT_PORT="$KC_MGMT_PORT" \
    -e KC_PROXY_HEADERS=xforwarded -e KC_PROXY_TRUSTED_ADDRESSES=127.0.0.0/8 \
    -e JAVA_OPTS_KC_HEAP=-XX:MaxRAMPercentage=70 \
    -e KC_DB_URL_HOST=127.0.0.1 -e KC_DB_URL_PORT="$PG_PORT" -e KC_DB_URL_DATABASE=keycloak \
    -e KC_DB_URL_PROPERTIES='?sslmode=require' \
    -e KC_DB_USERNAME=keycloak -e KC_DB_PASSWORD \
    -e KC_BOOTSTRAP_ADMIN_CLIENT_ID=coa-idp-bootstrap -e KC_BOOTSTRAP_ADMIN_CLIENT_SECRET \
    -e KC_SPI_EVENTS_LISTENER_JBOSS_LOGGING_SUCCESS_LEVEL=info \
    "$KC_IMAGE" >/dev/null
}
echo "== Keycloak on http://127.0.0.1:$KC_PORT/idp (public base https://$ENTRY_IP:$ENTRY_PORT/idp)"
start_keycloak

echo "== JWKS-only listener on http://127.0.0.1:$JWKS_PORT (what verifiers are admitted to)"
docker run -d --name "$JWKS_NAME" --network host \
  -e JWKS_LISTEN_PORT="$JWKS_PORT" -e JWKS_UPSTREAM="127.0.0.1:$KC_PORT" \
  "$JWKS_IMAGE" >/dev/null

echo "== entry stand-in on https://$ENTRY_IP:$ENTRY_PORT"
python3 "$ROOT/idp/scripts/tls_proxy.py" --listen-host "$ENTRY_IP" --listen-port "$ENTRY_PORT" \
  --upstream "http://127.0.0.1:$KC_PORT" --cert "$STATE_DIR/entry.pem" --key "$STATE_DIR/entry.key" \
  >"$STATE_DIR/proxy.log" 2>&1 &
echo $! >"$STATE_DIR/proxy.pid"

export IDP_BASE_URL="http://127.0.0.1:$KC_PORT/idp"
export IDP_GATE_LAUNCHPAD_ORIGIN="https://$ENTRY_IP:$LP_PORT"

echo "== Launchpad console stand-in on $IDP_GATE_LAUNCHPAD_ORIGIN (takes the logout notices)"
# The interpreter itself, not `uv run`, so that the recorded pid is the listener's.
GATE_PYTHON="$(cd "$ROOT" && uv run --quiet python -c 'import sys; print(sys.executable)')"
"$GATE_PYTHON" "$ROOT/idp/scripts/logout_receiver.py" --listen-host "$ENTRY_IP" --listen-port "$LP_PORT" \
  --cert "$STATE_DIR/entry.pem" --key "$STATE_DIR/entry.key" --ca-file "$STATE_DIR/ca.pem" \
  --issuer "https://$ENTRY_IP:$ENTRY_PORT/idp/realms/$REALM" \
  --jwks-url "https://$ENTRY_IP:$ENTRY_PORT/idp/realms/$REALM/protocol/openid-connect/certs" \
  --audience launchpad-web --record "$STATE_DIR/logout-notices.jsonl" >"$STATE_DIR/receiver.log" 2>&1 &
echo $! >"$STATE_DIR/receiver.pid"
export IDP_ENTRY_ORIGIN="https://$ENTRY_IP:$ENTRY_PORT"
export IDP_BOOTSTRAP_CLIENT_ID=coa-idp-bootstrap
export IDP_BOOTSTRAP_CLIENT_SECRET="$KC_BOOTSTRAP_ADMIN_CLIENT_SECRET"
# The first administrator, named by a login name and no e-mail
# (IDP_ADMIN_EMAIL may be exported beforehand to run the gate with an address as well).
export IDP_ADMIN_USERNAME="${IDP_ADMIN_USERNAME:-admin}"
export IDP_GATE_CA_FILE="$STATE_DIR/ca.pem"
export IDP_GATE_STATE_DIR="$STATE_DIR"
export IDP_GATE_KC_MGMT_URL="http://127.0.0.1:$KC_MGMT_PORT/idp"
export IDP_GATE_JWKS_ORIGIN="http://127.0.0.1:$JWKS_PORT"

echo "== initialize (first run)"
python3 "$ROOT/idp/init/idp_init.py" | tee "$STATE_DIR/init-1.json"
echo "== initialize (second run: must create nothing)"
python3 "$ROOT/idp/init/idp_init.py" | tee "$STATE_DIR/init-2.json"

cd "$ROOT"
echo "== verify (phase 1)"
uv run --quiet python idp/scripts/verify_oidc.py --phase before-restart

echo "== container logs: sign-in events are recorded, secrets are not"
docker logs "$KC_NAME" >"$STATE_DIR/kc.log" 2>&1
docker logs "$JWKS_NAME" >"$STATE_DIR/jwks.log" 2>&1
docker logs "$PG_NAME" >"$STATE_DIR/pg.log" 2>&1
log_ok=true
grep -q 'type="LOGIN"' "$STATE_DIR/kc.log" || { echo "FAIL log   no successful sign-in event in the Keycloak log"; log_ok=false; }
grep -q 'type="LOGIN_ERROR"' "$STATE_DIR/kc.log" || { echo "FAIL log   no failed sign-in event in the Keycloak log"; log_ok=false; }
for secret in "$IDP_ADMIN_PASSWORD" "$IDP_GATE_ADMIN_NEW_PASSWORD" "$KC_BOOTSTRAP_ADMIN_CLIENT_SECRET" "$POSTGRES_PASSWORD"; do
  if grep -qF -- "$secret" "$STATE_DIR/kc.log" "$STATE_DIR/jwks.log" "$STATE_DIR/pg.log" "$STATE_DIR/proxy.log"; then
    echo "FAIL log   a secret appears in a container or proxy log"
    log_ok=false
  fi
done
if grep -qE 'eyJ[A-Za-z0-9_-]{20,}\.eyJ' "$STATE_DIR/kc.log" "$STATE_DIR/jwks.log" "$STATE_DIR/proxy.log"; then
  echo "FAIL log   a token appears in a container or proxy log"
  log_ok=false
fi
$log_ok || exit 1
echo "PASS log   sign-in success and failure events are in the Keycloak log; no secret or token in any log"

echo "== replace the Keycloak container (same database)"
docker rm -f -v "$KC_NAME" >/dev/null
start_keycloak
PYTHONPATH="$ROOT/idp/init" python3 -c "
import os, idp_init
idp_init.wait_until_ready(idp_init.config_from_env(dict(os.environ)))
"
echo "== verify (phase 2)"
uv run --quiet python idp/scripts/verify_oidc.py --phase after-restart

if $KEEP; then
  echo "left running; stop with: idp/scripts/run_local.sh --down"
fi
