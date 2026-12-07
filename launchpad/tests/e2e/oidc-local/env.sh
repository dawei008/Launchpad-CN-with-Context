#!/usr/bin/env bash
# A throwaway, local copy of the two halves of unified sign-in:
#
#   identity provider   PostgreSQL + the Keycloak image COA builds (idp/keycloak/Dockerfile).
#                       The realm AND the console's `launchpad-web` login client are created by
#                       the platform's OWN initializer (coa/idp/init/idp_init.py, given the
#                       console's origin as the deployment gives it); realm.py then checks that
#                       the back-channel logout address was registered and adds synthetic
#                       users. An nginx stands where COA's entry does and forwards only the two
#                       public prefixes
#   Launchpad           the backend of THIS checkout (uvicorn, prod mode) behind the product's
#                       own nginx site (infra/ec2/nginx-site.sh) serving frontend/dist
#
# Both are reached over TLS by IP address (no host names), with server certificates issued by
# ONE private CA — the shape of the deployment. Nothing here can reach AWS: bogus credentials,
# instance metadata off, every non-local request sent to a dead proxy.
#
#   env.sh up      start everything (idempotent)        env.sh down   stop and delete everything
#   env.sh backend restart the backend only (OIDC_E2E_SESSION_TTL=<seconds> to shorten sessions)
#   env.sh fresh-console   restart the backend on an empty ledger (run.py expects one)
#   env.sh other-up   INSTEAD of `up`: the console on a provider that is NOT Keycloak (Dex), through
#                       the generic adapter (LAUNCHPAD_OIDC_PROVIDER=generic); other_provider.py walks it
#
# State (certificates, generated passwords, the ledger, logs) lives OUTSIDE the repository in
# $OIDC_E2E_STATE (default /tmp/launchpad-oidc-e2e) and is deleted by `down`.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHPAD="$(cd "$HERE/../../.." && pwd)"
REPO="$(cd "$LAUNCHPAD/.." && pwd)"
STATE="${OIDC_E2E_STATE:-/tmp/launchpad-oidc-e2e}"
# the identity provider's initializer: this checkout's, or another checkout's (read-only)
COA_SRC="${OIDC_E2E_COA_SRC:-$REPO/coa}"

HOST_IP="${OIDC_E2E_HOST_IP:-$(hostname -I | awk '{print $1}')}"
# all below the kernel's ephemeral range (32768+): a port there can be in use by any
# process's outbound connection at the moment a server here wants to bind it.
# OIDC_E2E_PORT_SHIFT (10, 20 … 90) moves all seven, for a second copy on a machine where
# one is already up; give that copy its own state directory and container names as well.
PORT_SHIFT="${OIDC_E2E_PORT_SHIFT:-0}"
case "$PORT_SHIFT" in
  0|10|20|30|40|50|60|70|80|90) ;;
  *) echo "OIDC_E2E_PORT_SHIFT must be 0 or 10, 20 … 90 (the ports must not land on each other)" >&2; exit 2 ;;
esac
LP_PORT=$((28443 + PORT_SHIFT))        # the console (TLS, nginx)
KC_PORT=$((28444 + PORT_SHIFT))        # the identity provider's public address (TLS, nginx as COA's entry)
KC_HTTP_PORT=$((28080 + PORT_SHIFT))   # Keycloak itself, plain HTTP, loopback only
KC_MGMT_PORT=$((28900 + PORT_SHIFT))
PG_PORT=$((28432 + PORT_SHIFT))
BACKEND_PORT=$((28800 + PORT_SHIFT))   # the Launchpad backend, loopback only
COA_STUB_PORT=$((28801 + PORT_SHIFT))  # what answers behind COA's entry (coa_entry_stub.py), loopback only
DEX_PORT=$((28446 + PORT_SHIFT))       # the OTHER identity provider (Dex, TLS itself); `other-up` only
# the console bundle nginx serves: this checkout's build, or one built elsewhere (read-only)
DIST="${OIDC_E2E_DIST:-$LAUNCHPAD/frontend/dist}"

LP_ORIGIN="https://$HOST_IP:$LP_PORT"
KC_ORIGIN="https://$HOST_IP:$KC_PORT"
REALM="${OIDC_E2E_REALM:-platform}"   # the initializer's default
ISSUER="$KC_ORIGIN/idp/realms/$REALM"

PG_NAME="${OIDC_E2E_PG_NAME:-lp-oidc-e2e-pg}"
KC_NAME="${OIDC_E2E_KC_NAME:-lp-oidc-e2e-kc}"
KC_IMAGE="${OIDC_E2E_KC_IMAGE:-coa-idp-local-keycloak:local}"   # docker build coa/idp/keycloak
PG_IMAGE="${OIDC_E2E_PG_IMAGE:-postgres:17}"
# A second identity provider that is NOT Keycloak, for the generic adapter
# (launchpad/docs/cn/interfaces/users-and-ownership.md §9): Dex, one static binary, in memory.
DEX_NAME="${OIDC_E2E_DEX_NAME:-lp-oidc-e2e-dex}"
DEX_IMAGE="${OIDC_E2E_DEX_IMAGE:-ghcr.io/dexidp/dex:v2.41.1}"
DEX_ISSUER="https://$HOST_IP:$DEX_PORT/dex"

NGINX_DIR="$STATE/nginx"
BACKEND_PID="$STATE/backend.pid"
BACKEND_LOG="$STATE/backend.log"

no_aws_env() {
  export AWS_EC2_METADATA_DISABLED=true AWS_ACCESS_KEY_ID=e2e-none AWS_SECRET_ACCESS_KEY=e2e-none
  export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
  unset AWS_PROFILE AWS_SESSION_TOKEN AWS_DEFAULT_PROFILE
  export HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9
  export https_proxy=$HTTPS_PROXY http_proxy=$HTTP_PROXY
  export NO_PROXY="127.0.0.1,localhost,$HOST_IP" no_proxy="127.0.0.1,localhost,$HOST_IP"
}

secret() {  # secret <name> [hex-bytes] — generated once per run, 0600, never printed
  local file="$STATE/secrets/$1"
  if [ ! -s "$file" ]; then
    mkdir -p "$STATE/secrets" && chmod 700 "$STATE/secrets"
    (umask 077; openssl rand -hex "${2:-16}" >"$file")
  fi
  cat "$file"
}

certs() {
  [ -s "$STATE/certs/server.pem" ] && return 0
  mkdir -p "$STATE/certs" && chmod 700 "$STATE/certs"
  (
    cd "$STATE/certs"
    # Two levels, as COA's entry does: a CA users import once, a server certificate under it.
    # The key identifiers are not decoration: Python 3.13 verifies with VERIFY_X509_STRICT and
    # refuses a chain without them.
    openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj "/CN=launchpad oidc e2e CA" \
      -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" \
      -addext "subjectKeyIdentifier=hash" -keyout ca.key -out ca.pem 2>/dev/null
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$HOST_IP" -keyout server.key -out server.csr \
      2>/dev/null
    printf '%s\n' "subjectAltName=IP:$HOST_IP,IP:127.0.0.1" "basicConstraints=CA:FALSE" \
      "keyUsage=critical,digitalSignature,keyEncipherment" "extendedKeyUsage=serverAuth" \
      "subjectKeyIdentifier=hash" "authorityKeyIdentifier=keyid" >server.ext
    openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 7 \
      -extfile server.ext -out server.pem 2>/dev/null
    chmod 644 ca.pem   # the Keycloak container (another uid) reads it as its truststore
  )
}

start_pg() {
  docker container inspect "$PG_NAME" >/dev/null 2>&1 && return 0
  export POSTGRES_PASSWORD; POSTGRES_PASSWORD="$(secret pg)"
  # the database is as throwaway as the rest: on a tmpfs, gone with the container
  docker run -d --name "$PG_NAME" --network host --tmpfs /var/lib/postgresql/data \
    -e POSTGRES_USER=keycloak -e POSTGRES_DB=keycloak -e POSTGRES_PASSWORD \
    "$PG_IMAGE" -p "$PG_PORT" -c listen_addresses=127.0.0.1 \
    -c ssl=on -c ssl_cert_file=/etc/ssl/certs/ssl-cert-snakeoil.pem \
    -c ssl_key_file=/etc/ssl/private/ssl-cert-snakeoil.key >/dev/null
  for _ in $(seq 1 90); do
    docker exec "$PG_NAME" pg_isready -h 127.0.0.1 -p "$PG_PORT" -U keycloak >/dev/null 2>&1 \
      && return 0
    sleep 1
  done
  echo "postgres did not start" >&2; return 1
}

# The options of COA's task definition (coa/idp/scripts/run_local.sh); names and ports differ,
# and the shared CA is in Keycloak's truststore so its back-channel logout call to the
# console's https address verifies.
start_kc() {
  docker container inspect "$KC_NAME" >/dev/null 2>&1 && return 0
  export KC_DB_PASSWORD KC_BOOTSTRAP_ADMIN_CLIENT_SECRET
  KC_DB_PASSWORD="$(secret pg)"
  KC_BOOTSTRAP_ADMIN_CLIENT_SECRET="$(secret kc-bootstrap 24)"
  docker run -d --name "$KC_NAME" --network host \
    -e KC_HOSTNAME="$KC_ORIGIN/idp" \
    -e KC_HTTP_ENABLED=true -e KC_HTTP_HOST=127.0.0.1 -e KC_HTTP_PORT="$KC_HTTP_PORT" \
    -e KC_HTTP_MANAGEMENT_PORT="$KC_MGMT_PORT" \
    -e KC_PROXY_HEADERS=xforwarded -e KC_PROXY_TRUSTED_ADDRESSES=127.0.0.0/8 \
    -e JAVA_OPTS_KC_HEAP=-XX:MaxRAMPercentage=40 \
    -e KC_DB_URL_HOST=127.0.0.1 -e KC_DB_URL_PORT="$PG_PORT" -e KC_DB_URL_DATABASE=keycloak \
    -e KC_DB_URL_PROPERTIES='?sslmode=require' \
    -e KC_DB_USERNAME=keycloak -e KC_DB_PASSWORD \
    -e KC_BOOTSTRAP_ADMIN_CLIENT_ID=coa-idp-bootstrap -e KC_BOOTSTRAP_ADMIN_CLIENT_SECRET \
    -v "$STATE/certs/ca.pem:/etc/e2e-ca.pem:ro" -e KC_TRUSTSTORE_PATHS=/etc/e2e-ca.pem \
    "$KC_IMAGE" >/dev/null
}

idp_env() {
  export IDP_BASE_URL="http://127.0.0.1:$KC_HTTP_PORT/idp"
  export IDP_ENTRY_ORIGIN="$KC_ORIGIN"
  export IDP_BOOTSTRAP_CLIENT_ID=coa-idp-bootstrap
  export IDP_BOOTSTRAP_CLIENT_SECRET; IDP_BOOTSTRAP_CLIENT_SECRET="$(secret kc-bootstrap 24)"
  # the provider's first administrator signs in as `admin`; the console's
  # built-in administrator is `local-admin` (launchpad_env below)
  export IDP_ADMIN_USERNAME="admin"
  export IDP_ADMIN_EMAIL="coa.admin@example.com"
  export IDP_ADMIN_PASSWORD; IDP_ADMIN_PASSWORD="$(secret coa-admin-password 12)"
  export IDP_REALM="$REALM"
  # what the identity stack hands the initializer: it creates `launchpad-web` for this origin
  export IDP_LAUNCHPAD_ORIGIN="$LP_ORIGIN"
  # (nothing for the data pages at the provider but the console's own client: the browser
  # holds no token and never returns from the provider to an address of theirs)
  export OIDC_E2E_STATE="$STATE" OIDC_E2E_LP_ORIGIN="$LP_ORIGIN" OIDC_E2E_COA_SRC="$COA_SRC"
  export PYTHONDONTWRITEBYTECODE=1
}

kc_locations() {  # the forwarding rules of COA's entry (coa docs/cn/interfaces/idp.md §4)
  local prefix
  for prefix in "/idp/realms/$REALM/" "/idp/resources/"; do
    cat <<NGINX
  location $prefix {
    proxy_pass http://127.0.0.1:$KC_HTTP_PORT;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header Forwarded "";
    proxy_set_header X-Forwarded-For \$remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-Host $HOST_IP:$KC_PORT;
    proxy_set_header X-Forwarded-Port $KC_PORT;
  }
NGINX
  done
  echo "  location /idp/ { return 404; }"
}

# The data pages' host side, with the host's own scripts: infra/ec2/data-pages.sh reads the
# stack's settings parameter (here a fake `aws` that answers what the template would have
# stored for CoaEntryOrigin = this entry) and writes runtime-config.json and the origin the
# site forwards to.
data_pages() {
  mkdir -p "$STATE/fake-bin" "$STATE/data-pages"
  cat >"$STATE/fake-bin/aws" <<AWS
#!/usr/bin/env bash
# the host stack's /launchpad/<EnvName>/data-pages parameter, as the template writes it
case "\$*" in
  "ssm get-parameter --name /launchpad/e2e/data-pages "*)
    echo '{"entryOrigin": "$KC_ORIGIN", "clientId": "coa-mcp-cli"}' ;;
  *) echo "unexpected aws call: \$*" >&2; exit 1 ;;
esac
AWS
  chmod +x "$STATE/fake-bin/aws"
  printf '%s\n' "LAUNCHPAD_ENV_NAME=e2e" "LAUNCHPAD_REGION=cn-northwest-1" \
    "LAUNCHPAD_OIDC_ISSUER=$ISSUER" >"$STATE/host-env"
  # shellcheck disable=SC1091
  source "$LAUNCHPAD/infra/ec2/data-pages.sh"
  PATH="$STATE/fake-bin:$PATH" refresh_data_pages "$STATE/host-env" "$STATE/data-pages"
}

render_nginx() {
  mkdir -p "$NGINX_DIR/tmp" "$STATE/media"
  # shellcheck disable=SC1091
  source "$LAUNCHPAD/infra/ec2/nginx-site.sh"
  local site coa_entry
  data_pages
  coa_entry="$(grep -m1 -E '^COA_ENTRY_ORIGIN=' "$STATE/data-pages/data-pages.env" | cut -d= -f2-)"
  # Launchpad's site exactly as a host renders it, bound to this address and certificate,
  # the entry's CA and the generated runtime configuration
  site="$(render_nginx_site true "$LP_PORT" "$DIST" "$BACKEND_PORT" "$STATE/media" \
    "$coa_entry" "$STATE/certs/ca.pem" "$STATE/data-pages/runtime-config.json")"
  site="${site//listen $LP_PORT ssl default_server /listen $HOST_IP:$LP_PORT ssl }"
  site="${site//\/etc\/nginx\/launchpad-tls\/cert.pem/$STATE/certs/server.pem}"
  site="${site//\/etc\/nginx\/launchpad-tls\/key.pem/$STATE/certs/server.key}"
  cat >"$NGINX_DIR/nginx.conf" <<NGINX
pid $NGINX_DIR/nginx.pid;
error_log $NGINX_DIR/error.log warn;
worker_processes 1;
events { worker_connections 256; }
http {
  include /etc/nginx/mime.types;
  default_type application/octet-stream;
  access_log $NGINX_DIR/access.log;
  client_body_temp_path $NGINX_DIR/tmp/body;
  proxy_temp_path $NGINX_DIR/tmp/proxy;
  fastcgi_temp_path $NGINX_DIR/tmp/fastcgi;
  uwsgi_temp_path $NGINX_DIR/tmp/uwsgi;
  scgi_temp_path $NGINX_DIR/tmp/scgi;
$site
server {   # stands where COA's entry does, on its own port of the same address
  listen $HOST_IP:$KC_PORT ssl;
  ssl_certificate $STATE/certs/server.pem;
  ssl_certificate_key $STATE/certs/server.key;
  server_tokens off;
$(kc_locations)
  # what COA's entry answers besides the identity provider: its API, the runtimes, the
  # site bucket's files and its own health — here a stand-in (coa_entry_stub.py) that
  # checks every token with COA's own verifier. The request URI is passed on untouched.
  location ~ ^/(api|agentcore|questions|downloads|files)/ {
    proxy_pass http://127.0.0.1:$COA_STUB_PORT;
    proxy_http_version 1.1;
    proxy_set_header Host \$http_host;
    # the TCP peer, which the real entry reads off the connection itself: a console token is
    # accepted from the console host's address only
    proxy_set_header X-Stub-Peer \$remote_addr;
    # like the entry itself: an answer is passed on as it is written, however long it was silent
    proxy_buffering off;
    proxy_read_timeout 900s;
  }
  location = /healthz { proxy_pass http://127.0.0.1:$COA_STUB_PORT; }
  location / { return 200 "entry stub\n"; }
}
}
NGINX
}

nginx_stop() {
  if [ -s "$NGINX_DIR/nginx.pid" ]; then kill "$(cat "$NGINX_DIR/nginx.pid")" 2>/dev/null || true; fi
  for _ in $(seq 1 30); do [ -e "$NGINX_DIR/nginx.pid" ] || break; sleep 0.1; done
}

nginx_start() {
  nginx_stop
  [ -s "$DIST/index.html" ] || {
    echo "$DIST is missing: (cd launchpad/frontend && npm ci && npm run build)" >&2
    return 1
  }
  render_nginx
  nginx -p "$NGINX_DIR/" -c "$NGINX_DIR/nginx.conf" 2>/dev/null
}

coa_stub_stop() {
  if [ -s "$STATE/coa-stub.pid" ]; then kill "$(cat "$STATE/coa-stub.pid")" 2>/dev/null || true; fi
  rm -f "$STATE/coa-stub.pid"
}

coa_stub_start() {
  coa_stub_stop
  (
    cd "$LAUNCHPAD/backend"
    NO_PROXY='*' PYTHONPATH="$COA_SRC/entry/src" PYTHONDONTWRITEBYTECODE=1 \
      COA_STUB_PORT="$COA_STUB_PORT" COA_STUB_ISSUER="$ISSUER" COA_STUB_CA="$STATE/certs/ca.pem" \
      COA_STUB_JWKS="http://127.0.0.1:$KC_HTTP_PORT/idp/realms/$REALM/protocol/openid-connect/certs" \
      COA_STUB_LOG="$STATE/coa-entry.jsonl" COA_STUB_CONSOLE_ADDRESSES="$HOST_IP" \
      COA_STUB_USERINFO="http://127.0.0.1:$KC_HTTP_PORT/idp/realms/$REALM/protocol/openid-connect/userinfo" \
      COA_STUB_PUBLIC_HOST="$HOST_IP" COA_STUB_PUBLIC_PORT="$KC_PORT" \
      nohup uv run --frozen python "$HERE/coa_entry_stub.py" >"$STATE/coa-stub.log" 2>&1 &
    echo $! >"$STATE/coa-stub.pid"
  )
  for _ in $(seq 1 120); do
    curl -fsS --noproxy '*' "http://127.0.0.1:$COA_STUB_PORT/healthz" >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  echo "the COA entry stand-in did not start; see $STATE/coa-stub.log" >&2; return 1
}

backend_stop() {
  if [ -s "$BACKEND_PID" ]; then
    local pid; pid="$(cat "$BACKEND_PID")"
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 100); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
    rm -f "$BACKEND_PID"
  fi
}

backend_start() {
  backend_stop
  no_aws_env
  export LAUNCHPAD_RUN_MODE=prod                 # Secure cookies, as on the hosts
  export LAUNCHPAD_ENV_NAME=e2e                  # the backend refuses to start without one
  export LAUNCHPAD_DATABASE_URL="sqlite:///$STATE/launchpad.db"
  export LAUNCHPAD_SESSION_SECRET_FILE="$STATE/session_secret"
  # the only name a prod-mode backend starts with
  export LAUNCHPAD_AUTH_USERNAME=local-admin
  export LAUNCHPAD_AUTH_PASSWORD; LAUNCHPAD_AUTH_PASSWORD="$(secret launchpad-admin-password 20)"  # prod mode refuses a weak one
  export LAUNCHPAD_PUBLIC_BASE_URL="$LP_ORIGIN"
  export LAUNCHPAD_OIDC_ISSUER="${OIDC_E2E_ISSUER:-$ISSUER}"
  export LAUNCHPAD_OIDC_CLIENT_ID=launchpad-web
  # Keycloak generated it; realm.py read it back (in a deployment: the credentials secret)
  export LAUNCHPAD_OIDC_CLIENT_SECRET="${OIDC_E2E_BACKEND_CLIENT_SECRET:-$(cat "$STATE/secrets/launchpad-web-client")}"
  if [ "${OIDC_E2E_BACKEND_CA:-on}" = on ]; then
    export LAUNCHPAD_OIDC_CA_BUNDLE="$STATE/certs/ca.pem"
  fi
  if [ -n "${OIDC_E2E_SESSION_TTL:-}" ]; then
    export LAUNCHPAD_AUTH_SESSION_TTL_SECONDS="$OIDC_E2E_SESSION_TTL"
  fi
  (
    cd "$LAUNCHPAD/backend"
    # the unit's own command line (infra/ec2/bootstrap-host.sh), on another port
    nohup uv run --frozen uvicorn app.main:app --host 127.0.0.1 --port "$BACKEND_PORT" \
      --proxy-headers --forwarded-allow-ips=127.0.0.1 >"$BACKEND_LOG" 2>&1 &
    echo $! >"$BACKEND_PID"
  )
  for _ in $(seq 1 240); do
    curl -fsS --noproxy '*' "http://127.0.0.1:$BACKEND_PORT/api/health" >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  echo "backend did not start; see $BACKEND_LOG" >&2; tail -20 "$BACKEND_LOG" >&2; return 1
}

# The other provider: one confidential client for the console, one person, nothing else —
# what an administrator of an external provider would register.
# No realm, no initializer, no optional scope, no directory.
start_dex() {
  docker rm -f "$DEX_NAME" >/dev/null 2>&1 || true
  mkdir -p "$STATE/dex"
  local password hash
  password="$(secret dex-alice-password 12)"
  # the image's own template tool computes the bcrypt hash Dex wants; never printed
  hash="$(docker run --rm -e PW="$password" --entrypoint gomplate "$DEX_IMAGE" \
    -i '{{ crypto.Bcrypt 10 (getenv "PW") }}')"
  (umask 077; secret dex-client-secret 24 >"$STATE/secrets/launchpad-web-client")
  (umask 077; cat >"$STATE/dex/config.yaml" <<DEX
issuer: $DEX_ISSUER
storage:
  type: memory
web:
  https: $HOST_IP:$DEX_PORT
  tlsCert: /tls/server.pem
  tlsKey: /tls/server.key
oauth2:
  skipApprovalScreen: true
staticClients:
  - id: launchpad-web
    name: Launchpad console
    secret: $(cat "$STATE/secrets/launchpad-web-client")
    redirectURIs:
      - $LP_ORIGIN/api/auth/oidc/callback
enablePasswordDB: true
staticPasswords:
  - email: alice@example.com
    username: alice
    userID: 3f6b1c1e-7d0a-4c58-9a51-5d1f0a7d2b11
    hash: "$hash"
DEX
  )
  docker run -d --name "$DEX_NAME" --network host --user "$(id -u):$(id -g)" \
    -v "$STATE/dex/config.yaml:/cfg/config.yaml:ro" \
    -v "$STATE/certs/server.pem:/tls/server.pem:ro" -v "$STATE/certs/server.key:/tls/server.key:ro" \
    --entrypoint dex "$DEX_IMAGE" serve /cfg/config.yaml >/dev/null
  for _ in $(seq 1 60); do
    curl -fsS --noproxy '*' --cacert "$STATE/certs/ca.pem" \
      "$DEX_ISSUER/.well-known/openid-configuration" >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  echo "Dex did not start" >&2; docker logs "$DEX_NAME" 2>&1 | tail -20 >&2; return 1
}

other_up() {
  mkdir -p "$STATE"; chmod 700 "$STATE"
  certs
  start_dex
  # the one person there, in the shape realm.py leaves for run.py's helpers
  (umask 077; printf '{"alice@example.com": {"password": "%s", "sub": null, "temporary": false}}\n' \
    "$(secret dex-alice-password 12)" >"$STATE/users.json")
  nginx_start
  export LAUNCHPAD_OIDC_PROVIDER=generic OIDC_E2E_ISSUER="$DEX_ISSUER"
  backend_start
  echo "console: $LP_ORIGIN   issuer (Dex): $DEX_ISSUER   state: $STATE"
}

up() {
  mkdir -p "$STATE"; chmod 700 "$STATE"
  certs
  start_pg
  start_kc
  idp_env
  echo "== COA initializer (coa/idp/init/idp_init.py), entry origin $KC_ORIGIN"
  NO_PROXY='*' python3 "$COA_SRC/idp/init/idp_init.py" >"$STATE/idp-init.json"
  echo "== synthetic users (and: the initializer registered the back-channel logout address)"
  NO_PROXY='*' python3 "$HERE/realm.py"
  coa_stub_start
  nginx_start
  backend_start
  echo "console: $LP_ORIGIN   issuer: $ISSUER   state: $STATE"
}

down() {
  backend_stop
  coa_stub_stop
  nginx_stop
  docker rm -f -v "$KC_NAME" "$PG_NAME" "$DEX_NAME" >/dev/null 2>&1 || true
  rm -rf "$STATE"
}

case "${1:-}" in
  up) up ;;
  other-up) other_up ;;
  down) down ;;
  backend) backend_start ;;
  fresh-console)  # an empty ledger (no accounts, as on a new installation) and the
    # synthetic users as realm.py leaves them (the temporary password is temporary again)
    backend_stop; rm -f "$STATE/launchpad.db"*
    idp_env; NO_PROXY='*' python3 "$HERE/realm.py" >/dev/null
    backend_start ;;
  vars)  # what run.py needs (no secret values)
    idp_env
    printf '%s\n' "STATE=$STATE" "LP_ORIGIN=$LP_ORIGIN" "KC_ORIGIN=$KC_ORIGIN" "ISSUER=$ISSUER" \
      "REALM=$REALM" "KC_INTERNAL=$IDP_BASE_URL" "HOST_IP=$HOST_IP" "KC_NAME=$KC_NAME" \
      "BACKEND_LOG=$BACKEND_LOG" "COA_ENTRY_LOG=$STATE/coa-entry.jsonl" "DEX_ISSUER=$DEX_ISSUER"
    ;;
  *) echo "usage: $0 up|other-up|down|backend|fresh-console|vars" >&2; exit 2 ;;
esac
