#!/usr/bin/env bash
# Local check of the Keycloak sign-in code paths of this package (lib/auth.py, lib/oidc.py,
# lib/tls.py) against the real identity-provider image, before a China deployment exists.
#
# Starts PostgreSQL and the image built from idp/keycloak on host networking, bound to
# 127.0.0.1 only, behind idp/scripts/tls_proxy.py with a throwaway self-signed CA (IP SAN),
# initializes the realm with idp/init/idp_init.py, creates an administrator and a non-admin
# user with a temporary password, runs tools/keycloak_login_check.py, and removes everything.
# Same construction as idp/scripts/run_local.sh, with its own names and ports so that it
# never touches an instance that script started.
#
# Usage: tools/keycloak_local.sh [--keep | --down]
# No AWS access. Network only for image pulls (host networking: see RUNBOOK, docker note).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HERE="$ROOT/e2e-cn"
PG_PORT="${E2E_KC_PG_PORT:-35432}"; KC_PORT="${E2E_KC_PORT:-38080}"; KC_MGMT_PORT="${E2E_KC_MGMT_PORT:-39000}"
ENTRY_PORT="${E2E_KC_ENTRY_PORT:-38443}"; ENTRY_IP=127.0.0.1
PG_NAME=e2eprep-idp-pg; KC_NAME=e2eprep-idp-kc; PG_VOLUME=e2eprep-idp-pgdata
KC_IMAGE=e2eprep-idp-keycloak:local; PG_IMAGE="${E2E_KC_PG_IMAGE:-postgres:17}"
STATE_DIR="${TMPDIR:-/tmp}/e2eprep-idp-local"
KEEP=false; DOWN_ONLY=false
for a in "$@"; do case "$a" in --keep) KEEP=true ;; --down) DOWN_ONLY=true ;; *) echo "unknown argument $a" >&2; exit 2 ;; esac; done

down() {
  if [ -f "$STATE_DIR/proxy.pid" ]; then kill "$(cat "$STATE_DIR/proxy.pid")" 2>/dev/null || true; fi
  docker rm -f -v "$KC_NAME" "$PG_NAME" >/dev/null 2>&1 || true
  docker volume rm "$PG_VOLUME" >/dev/null 2>&1 || true
  rm -rf "$STATE_DIR"
}
assert_clean() {
  local left=""
  for n in "$KC_NAME" "$PG_NAME"; do docker container inspect "$n" >/dev/null 2>&1 && left="$left container:$n"; done
  docker volume inspect "$PG_VOLUME" >/dev/null 2>&1 && left="$left volume:$PG_VOLUME"
  [ -e "$STATE_DIR" ] && left="$left dir:$STATE_DIR"
  sleep 1
  for p in "$PG_PORT" "$KC_PORT" "$KC_MGMT_PORT" "$ENTRY_PORT"; do ss -ltn | grep -q ":$p " && left="$left port:$p"; done
  if [ -n "$left" ]; then echo "cleanup incomplete:$left" >&2; return 1; fi
  echo "== cleanup verified: no container, volume, listener or state directory left"
}
finish() { local s=$?; down; assert_clean || s=1; exit "$s"; }
if $DOWN_ONLY; then down; assert_clean; exit $?; fi

down
for p in "$PG_PORT" "$KC_PORT" "$KC_MGMT_PORT" "$ENTRY_PORT"; do
  if ss -ltn | grep -q ":$p "; then echo "port $p is in use; set E2E_KC_*_PORT" >&2; exit 2; fi
done
mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
$KEEP || trap finish EXIT

echo "== build the Keycloak image for this host's architecture"
docker build --network host -q -t "$KC_IMAGE" "$ROOT/idp/keycloak" >/dev/null

echo "== self-signed CA and entry certificate (SAN IP:$ENTRY_IP)"
(
  cd "$STATE_DIR"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=e2eprep local CA" \
    -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout ca.key -out ca.pem 2>/dev/null
  openssl req -newkey rsa:2048 -nodes -subj "/CN=$ENTRY_IP" -keyout entry.key -out entry.csr 2>/dev/null
  printf 'subjectAltName=IP:%s\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' "$ENTRY_IP" >entry.ext
  openssl x509 -req -in entry.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 -extfile entry.ext -out entry.pem 2>/dev/null
)

# Throwaway secrets: environment only, never a command line or a file.
export POSTGRES_PASSWORD KC_DB_PASSWORD KC_BOOTSTRAP_ADMIN_CLIENT_SECRET IDP_ADMIN_PASSWORD
POSTGRES_PASSWORD="$(openssl rand -hex 16)"; KC_DB_PASSWORD="$POSTGRES_PASSWORD"
KC_BOOTSTRAP_ADMIN_CLIENT_SECRET="$(openssl rand -hex 24)"; IDP_ADMIN_PASSWORD="$(openssl rand -hex 12)"
export E2E_VIEWER_PASSWORD E2E_VIEWER_NEW_PASSWORD
E2E_VIEWER_PASSWORD="$(openssl rand -hex 12)"; E2E_VIEWER_NEW_PASSWORD="$(openssl rand -hex 12)Aa1"

echo "== PostgreSQL on 127.0.0.1:$PG_PORT"
docker volume create "$PG_VOLUME" >/dev/null
docker run -d --name "$PG_NAME" --network host -v "$PG_VOLUME:/var/lib/postgresql/data" \
  -e POSTGRES_USER=keycloak -e POSTGRES_DB=keycloak -e POSTGRES_PASSWORD \
  "$PG_IMAGE" -p "$PG_PORT" -c listen_addresses=127.0.0.1 \
  -c ssl=on -c ssl_cert_file=/etc/ssl/certs/ssl-cert-snakeoil.pem \
  -c ssl_key_file=/etc/ssl/private/ssl-cert-snakeoil.key >/dev/null
for _ in $(seq 1 60); do docker exec "$PG_NAME" pg_isready -h 127.0.0.1 -p "$PG_PORT" -U keycloak >/dev/null 2>&1 && break; sleep 1; done

echo "== Keycloak on http://127.0.0.1:$KC_PORT/idp (public base https://$ENTRY_IP:$ENTRY_PORT/idp)"
docker run -d --name "$KC_NAME" --network host \
  -e KC_HOSTNAME="https://$ENTRY_IP:$ENTRY_PORT/idp" \
  -e KC_HTTP_ENABLED=true -e KC_HTTP_HOST=127.0.0.1 -e KC_HTTP_PORT="$KC_PORT" -e KC_HTTP_MANAGEMENT_PORT="$KC_MGMT_PORT" \
  -e KC_PROXY_HEADERS=xforwarded -e KC_PROXY_TRUSTED_ADDRESSES=127.0.0.0/8 -e JAVA_OPTS_KC_HEAP=-XX:MaxRAMPercentage=70 \
  -e KC_DB_URL_HOST=127.0.0.1 -e KC_DB_URL_PORT="$PG_PORT" -e KC_DB_URL_DATABASE=keycloak -e KC_DB_URL_PROPERTIES='?sslmode=require' \
  -e KC_DB_USERNAME=keycloak -e KC_DB_PASSWORD \
  -e KC_BOOTSTRAP_ADMIN_CLIENT_ID=coa-idp-bootstrap -e KC_BOOTSTRAP_ADMIN_CLIENT_SECRET "$KC_IMAGE" >/dev/null

echo "== entry stand-in on https://$ENTRY_IP:$ENTRY_PORT (forwards the one realm, /idp/realms/platform/, and /idp/resources/ only)"
python3 "$ROOT/idp/scripts/tls_proxy.py" --listen-host "$ENTRY_IP" --listen-port "$ENTRY_PORT" \
  --upstream "http://127.0.0.1:$KC_PORT" --cert "$STATE_DIR/entry.pem" --key "$STATE_DIR/entry.key" \
  >"$STATE_DIR/proxy.log" 2>&1 &
echo $! >"$STATE_DIR/proxy.pid"

export IDP_BASE_URL="http://127.0.0.1:$KC_PORT/idp" IDP_ENTRY_ORIGIN="https://$ENTRY_IP:$ENTRY_PORT"
export IDP_BOOTSTRAP_CLIENT_ID=coa-idp-bootstrap IDP_BOOTSTRAP_CLIENT_SECRET="$KC_BOOTSTRAP_ADMIN_CLIENT_SECRET"
export IDP_ADMIN_EMAIL="e2eprep-admin@example.com"
echo "== initialize the realm, add a non-admin user with a temporary password"
python3 "$ROOT/idp/init/idp_init.py" >"$STATE_DIR/init.json"
PYTHONPATH="$ROOT/idp/init" python3 -c "
import os, idp_init
c = idp_init.config_from_env(dict(os.environ))
idp_init.ensure_user(idp_init.KeycloakAdmin(c), c, email='e2eprep-viewer@example.com',
                     password=os.environ['E2E_VIEWER_PASSWORD'], groups=(), temporary=True)
# The initializer gives the first administrator a temporary password. The checks below sign
# in as the administrator without a browser to choose a new one, so it is made permanent here.
idp_init.ensure_user(idp_init.KeycloakAdmin(c), c, email=os.environ['IDP_ADMIN_EMAIL'],
                     password=os.environ['IDP_ADMIN_PASSWORD'], temporary=False, reset_password=True)
"

echo "== sign-in checks with this package's code"
# The client a person signs in at: the one the initializer made (its own constant, not a copy).
E2E_MCP_CLIENT_ID="$(PYTHONPATH="$ROOT/idp/init" python3 -c 'import idp_init; print(idp_init.DEFAULT_CLIENT_ID)')" \
E2E_BASE_URL="$IDP_ENTRY_ORIGIN" E2E_LOGIN=keycloak E2E_TLS=ca E2E_CA_FILE="$STATE_DIR/ca.pem" \
  E2E_ADMIN_USER="$IDP_ADMIN_EMAIL" E2E_ADMIN_PASSWORD="$IDP_ADMIN_PASSWORD" \
  E2E_VIEWER_USER=e2eprep-viewer@example.com E2E_RUN_ID="${E2E_RUN_ID:-keycloak-local}" \
  python3 "$HERE/tools/keycloak_login_check.py"
$KEEP && echo "left running; stop with: tools/keycloak_local.sh --down"
exit 0
